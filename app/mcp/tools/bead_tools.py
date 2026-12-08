"""
Bead MCP tools — silent task-tree tracking.

These tools are marked is_internal=True so their output never renders
in the user-facing stream.  The model calls them as part of its
internal workflow management; users see beads only when they explicitly
open the bead inspector UI or use a /beads slash command.

Tools:
  - bead_create: fork a new subtask from the current active bead
  - bead_complete: mark current active bead as done, resume parent
  - bead_status: view the current bead tree (model-internal introspection)
"""
import asyncio
import os
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from app.mcp.tools.base import BaseMCPTool
from app.utils.logging_utils import logger


# ---------------------------------------------------------------------------
# Shared ephemeral guard
# ---------------------------------------------------------------------------

_EPHEMERAL_SKIP = {"ok": True, "skipped": True, "reason": "ephemeral"}


def _is_ephemeral_context() -> bool:
    """Check if global ephemeral mode is active (beads shouldn't persist).

    This gate is env-only.  Persistence availability is handled by the
    storage layer, which falls back to a standalone bead file when the
    conversation's chat record isn't on disk (CLI sessions, new web
    conversations that haven't synced yet).
    """
    for var in ("ZIYA_EPHEMERAL", "ZIYA_EPHEMERAL_MODE"):
        if os.environ.get(var, "").lower() in ("1", "true", "yes"):
            logger.debug(f"📿 bead gate: ephemeral=True ({var} set)")
            return True
    return False


# ---------------------------------------------------------------------------
# Tool: bead_create
# ---------------------------------------------------------------------------

# Every bead tool reads the lineage root's chat record and takes the project's
# chat-record file lock.  None of them awaits anything, so as ``async def
# execute`` each ran entirely on the event loop: bead_create made about 520
# file calls there (34 ms idle, 2.7 s beside one CPU-bound thread, and for as
# long as another writer held the lock).  Each ``execute`` now runs its body,
# ``_execute_sync``, on a worker thread.
# tests/test_bead_tools_off_loop.py enforces this.


class BeadCreateInput(BaseModel):
    """Input schema for bead_create."""
    content: str = Field(..., description="Short description of the subtask or fork (2-80 chars)")
    status: str = Field(
        "active",
        description="Initial status: 'active' (work on it now) or 'parked' (note for later)",
    )
    context_hint: Optional[str] = Field(
        None,
        description="Brief note of what was being discussed, for later resumption",
    )


class BeadCreateTool(BaseMCPTool):
    """Create a new bead (subtask/fork) in the conversation's task tree."""

    name: str = "bead_create"
    description: str = (
        "[INTERNAL] Track a subtask or potential fork in the conversation. "
        "Creates a bead as a child of the current active bead. Use 'active' "
        "status to switch to working on it now, or 'parked' to note it for "
        "later without switching context. The user does not see this."
    )
    is_internal: bool = True
    InputSchema = BeadCreateInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        return await asyncio.to_thread(self._execute_sync, **kwargs)

    def _execute_sync(self, **kwargs) -> Dict[str, Any]:
        content = kwargs.get("content", "").strip()
        conversation_id = kwargs.get("conversation_id")
        if _is_ephemeral_context():
            return _EPHEMERAL_SKIP
        if not content:
            return {"ok": False, "error": True, "message": "content is required"}
        if len(content) > 200:
            content = content[:200]

        status = kwargs.get("status", "active")
        if status not in ("active", "parked"):
            status = "active"
        context_hint = kwargs.get("context_hint")

        try:
            from app.models.bead import Bead
            from app.storage.beads import (
                load_bead_tree, save_bead_tree, get_conversation_message_count,
                owner_ids, _get_conversation_id,
            )

            tree = load_bead_tree(conversation_id=conversation_id)
            # The tree may be shared with a parent, siblings and children
            # (they all write their lineage root's record).  "The current
            # bead" is this conversation's own, never one of theirs.
            active = tree.active_bead_for(owner_ids(conversation_id))
            parent_id = active.id if active else None

            # If creating an active bead, park the current one
            if status == "active" and active:
                active.status = "parked"

            # Record the conversation seam (user-visible message count at
            # creation) so a parked bead carries its divergence point.  This
            # is what branch-from-bead truncates at; None when the chat isn't
            # resolvable (CLI / not-yet-synced), which simply disables
            # branching for that bead.  See design/bead-branching.md.
            seam_index = get_conversation_message_count(conversation_id)
            # Anchor the seam AFTER the in-flight assistant turn.  At capture
            # time the persisted record ends at the HUMAN turn that triggered
            # this response; the assistant turn now deciding to spawn the bead
            # is still streaming and not yet persisted, so the raw count is
            # short by exactly that one turn.  Without the +1 the seam lands
            # one exchange early — the ribbon renders after the human message
            # and branch-from-bead excludes the turn that actually raised the
            # thread.  None (unresolvable chat: CLI / not-yet-synced) stays
            # None so branching remains disabled rather than coerced to 1.
            if seam_index is not None:
                seam_index += 1

            new_bead = Bead(
                parent_id=parent_id,
                content=content,
                status=status,
                context_hint=context_hint,
                message_index=seam_index,
                owner_conversation_id=_get_conversation_id(conversation_id),
            )
            tree.beads.append(new_bead)
            save_bead_tree(tree, conversation_id=conversation_id)

            logger.debug(
                f"📿 Bead created: [{new_bead.id[:8]}] {status} — {content[:60]}"
            )
            return {
                "ok": True,
                "bead_id": new_bead.id,
                "status": status,
                "tree_depth": len(tree.get_path_to_root(new_bead.id)),
                "parked_count": len(tree.parked_beads),
            }
        except Exception as e:
            logger.warning(f"bead_create failed: {e}")
            return {"ok": False, "error": True, "message": str(e)}


# ---------------------------------------------------------------------------
# Tool: bead_complete
# ---------------------------------------------------------------------------


def _resolve_bead_by_id(tree, bead_id: str):
    """Resolve a bead by exact id, then by unique prefix.

    bead_status renders ids truncated to 8 chars (bead_ + 3 hex) — and that
    truncated string is the only id surface the model is given, yet
    bead_complete historically matched only on the exact full id.  The shown
    id was therefore unusable as a completion key: a closed loop with no way
    out from the tool layer.  Accepting a unique prefix closes it.  A prefix
    matching more than one bead returns an ambiguity error rather than
    silently completing the wrong thread; exact match is tried first so a full
    id that is also a prefix of a longer id still resolves unambiguously.

    Returns (bead, None) on success or (None, error_dict) on failure;
    error_dict follows the {"ok": False, "error": True, "message": ...}
    surfacing contract.
    """
    exact = next((b for b in tree.beads if b.id == bead_id), None)
    if exact is not None:
        return exact, None
    prefix_hits = [b for b in tree.beads if b.id.startswith(bead_id)]
    if len(prefix_hits) == 1:
        return prefix_hits[0], None
    if len(prefix_hits) > 1:
        return None, {
            "ok": False, "error": True,
            "message": (
                f"Ambiguous bead id '{bead_id}' matches {len(prefix_hits)} "
                f"beads; provide more characters."
            ),
        }
    return None, {
        "ok": False, "error": True,
        "message": f"No bead matching id '{bead_id}'.",
    }


class BeadCompleteInput(BaseModel):
    """Input schema for bead_complete."""
    bead_id: Optional[str] = Field(
        None,
        description=(
            "ID of the bead to complete — exact id, or the unique 8-char prefix "
            "shown by bead_status. Works on a parked bead, not just the active "
            "one. Omit only to complete the current active bead."
        ),
    )


class BeadCompleteTool(BaseMCPTool):
    """Mark a bead as completed and resume its parent."""

    name: str = "bead_complete"
    description: str = (
        "[INTERNAL] Mark a subtask as done. With no argument it completes the "
        "current active bead; pass bead_id to complete a specific bead, "
        "including a parked one (the id shown by bead_status works). Resumes "
        "the parent bead (sets it active). Other parked beads remain parked "
        "for later. The user does not see this."
    )
    is_internal: bool = True
    InputSchema = BeadCompleteInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        return await asyncio.to_thread(self._execute_sync, **kwargs)

    def _execute_sync(self, **kwargs) -> Dict[str, Any]:
        bead_id = kwargs.get("bead_id")
        conversation_id = kwargs.get("conversation_id")
        if _is_ephemeral_context():
            return _EPHEMERAL_SKIP

        try:
            from app.storage.beads import load_bead_tree, owner_ids, save_bead_tree

            tree = load_bead_tree(conversation_id=conversation_id)
            owners = owner_ids(conversation_id)
            if bead_id:
                # Exact id, then unique-prefix, so the 8-char id shown by
                # bead_status is a usable completion key (see _resolve_bead_by_id).
                target, err = _resolve_bead_by_id(tree, bead_id)
                if err is not None:
                    return err
            else:
                target = tree.active_bead_for(owners)
                if not target:
                    # Another conversation's thread is closed by naming it,
                    # never by a call that names nothing.
                    others = tree.active_beads_of_others(owners)
                    if others:
                        ids = ", ".join(b.id for b in others[:10])
                        return {
                            "ok": False, "error": True,
                            "message": (
                                f"This conversation has no active bead. "
                                f"{len(others)} active bead(s) belong to other "
                                f"conversations that share this tree; pass "
                                f"bead_id to complete one of them: {ids}"
                            ),
                        }
                    # An all-parked tree is a normal state (every thread set
                    # aside).  Completing one IS supported — via bead_id — so
                    # name the candidates instead of dead-ending the caller.
                    parked = tree.parked_beads
                    if parked:
                        ids = ", ".join(b.id for b in parked[:10])
                        return {
                            "ok": False, "error": True,
                            "message": (
                                f"No active bead to complete; {len(parked)} "
                                f"parked. Pass bead_id to complete a parked "
                                f"bead: {ids}"
                            ),
                        }
                    return {"ok": False, "error": True, "message": "No active bead to complete"}

            target.status = "completed"

            # Resume parent if it exists and is parked
            if target.parent_id:
                parent = next((b for b in tree.beads if b.id == target.parent_id), None)
                if parent and parent.status == "parked":
                    parent.status = "active"

            # Resolve the origin thread if this bead was forked from another
            # conversation.  Completing a forked thread makes the origin's
            # parked note a stale lie — walk the lineage edge and complete it
            # too (best-effort; non-terminal origins only).  Done before the
            # local save so a resolve failure can't lose the local completion.
            origin_conv = getattr(target, "origin_conversation_id", None)
            origin_bead = getattr(target, "origin_bead_id", None)
            resolved_origin = None
            if origin_conv and origin_bead:
                try:
                    from app.storage.beads import resolve_origin_bead
                    resolved_origin = resolve_origin_bead(origin_conv, origin_bead)
                except Exception as e:
                    logger.debug(f"📿 origin resolve failed (non-fatal): {e}")

            save_bead_tree(tree, conversation_id=conversation_id)
            active = tree.active_bead_for(owners)
            return {
                "ok": True,
                "completed": target.id,
                "resumed": active.id if active else None,
                "parked_count": len(tree.parked_beads),
                **({"resolved_origin": resolved_origin} if resolved_origin else {}),
            }
        except Exception as e:
            logger.warning(f"bead_complete failed: {e}")
            return {"ok": False, "error": True, "message": str(e)}


# ---------------------------------------------------------------------------
# Tool: bead_status
# ---------------------------------------------------------------------------

class BeadStatusInput(BaseModel):
    """Input schema for bead_status (no required params)."""
    pass


class BeadStatusTool(BaseMCPTool):
    """View the current bead tree — active path and parked forks."""

    name: str = "bead_status"
    description: str = (
        "[INTERNAL] Inspect the conversation's task tree. Shows the active "
        "bead, its ancestry, and any parked (unfollowed) branches. Use this "
        "to orient yourself when resuming a complex conversation. "
        "The user does not see this."
    )
    is_internal: bool = True
    InputSchema = BeadStatusInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        return await asyncio.to_thread(self._execute_sync, **kwargs)

    def _execute_sync(self, **kwargs) -> Dict[str, Any]:
        if _is_ephemeral_context():
            return {"ok": True, "tree": "empty", "message": "Ephemeral — no beads tracked."}
        try:
            from app.storage.beads import load_bead_tree

            tree = load_bead_tree(conversation_id=kwargs.get("conversation_id"))
            if not tree.beads:
                return {"ok": True, "tree": "empty", "message": "No beads tracked yet."}

            from app.storage.beads import owner_ids
            owners = owner_ids(kwargs.get("conversation_id"))
            active = tree.active_bead_for(owners)
            others = tree.active_beads_of_others(owners)
            lines = []

            # Show active path
            if active:
                path = tree.get_path_to_root(active.id)
                lines.append("ACTIVE PATH (leaf → root):")
                for i, b in enumerate(path):
                    prefix = "→ " if i == 0 else "  " * i + "↑ "
                    lines.append(f"{prefix}[{b.id[:8]}] {b.content}")

            # Show parked beads
            parked = tree.parked_beads
            if parked:
                lines.append(f"\nPARKED ({len(parked)} unfollowed):")
                for b in parked:
                    hint = f" — {b.context_hint}" if b.context_hint else ""
                    lines.append(f"  ⏸ [{b.id[:8]}] {b.content}{hint}")

            if others:
                lines.append(
                    f"\nACTIVE IN OTHER CONVERSATIONS of this tree ({len(others)}; "
                    "theirs, completed only by bead_id):")
                for b in others:
                    lines.append(f"  ▶ [{b.id[:8]}] {b.content} "
                                 f"(conversation {b.owner_conversation_id[:8]})")

            # Summary
            # The active count was hardcoded to 1, so an all-parked tree
            # reported "1 active" and sent callers to complete an active
            # bead that did not exist.
            completed = [b for b in tree.beads if b.status == "completed"]
            lines.append(
                f"\nSummary: {len(tree.beads)} total, "
                f"{1 if active else 0} active, {len(parked)} parked, "
                f"{len(completed)} completed"
                + (f", {len(others)} active in other conversations" if others else "")
            )
            if active is None and parked:
                lines.append(
                    "No active bead — pass bead_id to bead_complete to close a "
                    "parked thread (the 8-char id above works)."
                )

            return {"ok": True, "tree": "\n".join(lines)}
        except Exception as e:
            logger.warning(f"bead_status failed: {e}")
            return {"ok": False, "error": True, "message": str(e)}