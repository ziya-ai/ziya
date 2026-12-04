"""
Bead data model — per-conversation task-tree nodes.

A bead represents a unit of work in a conversation.  Beads form a tree:
the root bead is the user's original intent, and child beads are subtasks
or forks identified during the conversation.  The model creates beads
silently as it works; the user can inspect the tree on demand to see
what threads are active, parked, or completed.

Design:
  - Invisible to the user during normal flow (tools are is_internal=True)
  - Stored on the Chat record as `_beads` (persists through sync)
  - Tree structure via parent_id references
  - The "active" bead is the one currently being worked on
  - "Parked" beads are threads identified but not yet followed
"""
import time
import uuid
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, PrivateAttr


class Bead(BaseModel):
    """A single node in the conversation's task tree."""

    id: str = Field(default_factory=lambda: f"bead_{uuid.uuid4().hex[:12]}")
    parent_id: Optional[str] = None
    content: str = Field(..., description="Short description of the task/subtask")
    status: str = Field(
        "active",
        description="One of: active, parked, completed, abandoned",
    )
    created_at: int = Field(default_factory=lambda: int(time.time() * 1000))
    message_index: Optional[int] = Field(
        None,
        description="Index of the message that spawned this bead",
    )
    context_hint: Optional[str] = Field(
        None,
        description="Brief note of what was being discussed when this was parked",
    )
    # ── Branch lineage (bead-branching, see design/bead-branching.md) ──
    # Set only on beads inherited into a fork via inherit_beads_for_seam;
    # None on natively-created beads.  Together they form the per-bead
    # backlink to the thread this bead was forked from — the scoping
    # reference that makes cross-conversation completion-propagation
    # possible (that behavior is deferred; this is the data prerequisite).
    origin_conversation_id: Optional[str] = Field(
        None,
        description="Conversation this bead was forked from (None if native)",
    )
    origin_bead_id: Optional[str] = Field(
        None,
        description="Bead id in the origin conversation this descends from",
    )
    # A fork, a spawned child and a handoff continuation keep their beads on
    # their lineage root's record, so one tree holds the threads of several
    # conversations.  The owner is the conversation that created the bead
    # (or last took it up from the bead chip).  None on beads written before
    # the field existed and in a branch's inherited copy: such a bead is
    # anyone's.
    owner_conversation_id: Optional[str] = Field(
        None,
        description="Conversation that created this bead (None if unknown)",
    )


class BeadTree(BaseModel):
    """The full bead tree for a conversation, plus helpers."""

    beads: List[Bead] = Field(default_factory=list)
    # The beads as storage.beads.load_bead_tree read them, by id.  A save
    # writes what differs from this onto the record as it is then, so two
    # conversations editing one tree keep each other's beads.  None on a
    # tree that was not loaded: it is written as given.
    _baseline: Optional[Dict[str, Dict[str, Any]]] = PrivateAttr(default=None)

    @property
    def active_bead(self) -> Optional[Bead]:
        """The single currently-active bead (most recently activated)."""
        active = [b for b in self.beads if b.status == "active"]
        if not active:
            return None
        # If multiple are active (shouldn't happen), pick most recent
        return max(active, key=lambda b: b.created_at)

    def active_bead_for(self, owners) -> Optional[Bead]:
        """The active bead a conversation may act on without naming it.

        ``owners`` is the set of conversation ids the caller answers for:
        itself and the segments it continues (storage.beads.owner_ids).  Its
        own beads and beads with no owner qualify; another conversation's
        active bead is reached by id only.  With no owners (a caller with no
        conversation id) this is the tree-wide ``active_bead``.
        """
        if not owners:
            return self.active_bead
        mine = [b for b in self.beads if b.status == "active"
                and (b.owner_conversation_id is None or b.owner_conversation_id in owners)]
        return max(mine, key=lambda b: b.created_at) if mine else None

    def active_beads_of_others(self, owners) -> List[Bead]:
        """Active beads that belong to conversations ``owners`` does not
        answer for."""
        if not owners:
            return []
        return [b for b in self.beads if b.status == "active"
                and b.owner_conversation_id is not None
                and b.owner_conversation_id not in owners]

    @property
    def parked_beads(self) -> List[Bead]:
        """All beads with status 'parked' — unfollowed threads."""
        return [b for b in self.beads if b.status == "parked"]

    def get_children(self, bead_id: str) -> List[Bead]:
        """Direct children of a bead."""
        return [b for b in self.beads if b.parent_id == bead_id]

    def get_path_to_root(self, bead_id: str) -> List[Bead]:
        """Ancestors from bead_id up to root, ordered leaf-first."""
        path = []
        by_id = {b.id: b for b in self.beads}
        current = by_id.get(bead_id)
        while current:
            path.append(current)
            current = by_id.get(current.parent_id) if current.parent_id else None
        return path
