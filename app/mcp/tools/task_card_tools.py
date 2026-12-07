"""
Task Card read/write MCP tools.

Lets an agent read and edit task-card *definitions* as part of a turn —
the capability gap that forced screenshot-driven debugging of cards
(the run record on disk is encrypted and needs the live server's DEK,
but card definitions are now plaintext, see
EncryptionPolicy.never_encrypted_categories).

These route through TaskCardStorage, which lives under the project the
request resolves to (request-scoped project_root ContextVar →
ProjectStorage.get_by_path → TaskCardStorage(project_dir)).  Reads/lists
are unrestricted; a write replaces a card's definition fields and bumps
updated_at via the same path the editor and API use.

Scope decision: cards are project-scoped, not conversation-scoped (many
cards per project, many runs per card), so these tools take an explicit
``card_id`` rather than resolving one from the conversation.  A
``task_card_list`` tool surfaces the ids/names so the agent can discover
the card to operate on; an optional ``bound_to_current_chat`` filter
narrows the list to cards launched in this conversation (via the
TaskBinding records) for the "fix the card above" flow.
"""
import asyncio
import json
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from app.mcp.tools.base import BaseMCPTool
from app.utils.logging_utils import logger


# ── Shared project resolution ───────────────────────────────────

def _resolve_card_storage() -> Dict[str, Any]:
    """Resolve TaskCardStorage for the current request's project.

    Returns {ok: True, storage, project, project_id} or
    {ok: False, error: <message>}.  Mirrors context_management's
    _resolve_chat_for_request but resolves to the project (cards are
    project-scoped), not a specific chat.
    """
    import os
    from app.context import get_project_root_or_none
    from app.storage.projects import ProjectStorage
    from app.storage.task_cards import TaskCardStorage
    from app.utils.paths import get_ziya_home, get_project_dir

    project_root = get_project_root_or_none() or os.environ.get("ZIYA_USER_CODEBASE_DIR")
    if not project_root:
        return {"ok": False,
                "error": "Cannot determine project root for the current request."}

    project = ProjectStorage(get_ziya_home()).get_by_path(project_root)
    if not project:
        return {"ok": False,
                "error": f"Project not registered for path: {project_root}"}

    return {
        "ok": True,
        "project": project,
        "project_id": project.id,
        "storage": TaskCardStorage(get_project_dir(project.id)),
    }


def _outer_scopes(res: Dict[str, Any], card: Any = None) -> tuple:
    """The scopes above a card's block tree: the project's deck scope and
    the card's own.  Both reach every task in the tree, so the cost lint
    must see them or it reports a task as unscoped that is not."""
    project = res.get("project") if res.get("ok") else None
    deck = getattr(getattr(project, "settings", None), "taskScope", None)
    return (deck, getattr(card, "scope", None))


def _validation_payload(root: Any, project_id: Optional[str],
                        outer_scopes: tuple = ()) -> Dict[str, Any]:
    """Run the launch-time validator on a block tree, as tool output.

    The same ``validate_card_tree`` the launch endpoint applies, surfaced
    here so an agent authoring a card learns about a defect at WRITE
    time — with the remedy text — rather than when the run reaches the
    block, which for a fan-out may be an hour of spend later.  Measured
    failure this closes: a ``for_each`` source naming the upstream block
    by its NAME; the validator now says which id to use instead, and an
    agent that sees that in the write response can fix it in the next
    turn without anything having run.

    ``root`` may be a Block or a plain dict (an unsaved tree from the
    agent).  A validator fault is reported, never raised: a broken
    validator must not make a card unwritable.
    """
    from app.models.task_card import Block
    from app.utils.task_card_validation import validate_card_tree
    try:
        block = root if isinstance(root, Block) else Block(**(root or {}))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "errors": [{
            "path": "(root)", "block_id": "",
            "message": f"root is not a valid block tree: {e}",
        }], "warnings": []}
    try:
        from app.context import get_project_root_or_none
        from app.utils.task_card_costs import LiveCardCosts
        project_root = get_project_root_or_none()
        res = validate_card_tree(
            block, project_id=project_id, project_root=project_root,
            # Authoring is where a card's per-call cost can still be changed
            # for nothing, and this process holds the live tool set.
            outer_scopes=outer_scopes,
            costs=LiveCardCosts(project_id, project_root),
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(f"task_card validation skipped: {e}")
        return {"ok": True, "errors": [], "warnings": [],
                "note": f"validation skipped: {e}"}

    def _f(f):
        return {"path": f.path, "block_id": f.block_id, "message": f.message}

    return {
        "ok": res.ok,
        "errors": [_f(f) for f in res.errors],
        "warnings": [_f(f) for f in res.warnings],
        # The launch endpoint refuses on errors; say so here, so the
        # agent knows a write with errors is a card that cannot run.
        "launchable": res.ok,
    }


# ── Tool: task_card_list ────────────────────────────────────────

class TaskCardListInput(BaseModel):
    """Input schema for task_card_list."""
    bound_to_current_chat: bool = Field(
        False,
        description=("If true, list only cards launched in the current "
                     "conversation (via task bindings) — the 'fix the card "
                     "above' case.  If false, list all cards in the project."),
    )


class TaskCardListTool(BaseMCPTool):
    """List task cards in the current project (id, name, root block type)."""

    name: str = "task_card_list"
    description: str = (
        "List Task Cards in the current project so you can find the card_id "
        "to read or edit.  Returns id, name, description, and root block "
        "type for each.  Set bound_to_current_chat=true to list only cards "
        "launched in this conversation (the 'fix the task card above' case)."
    )
    InputSchema = TaskCardListInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        # Card storage reads every card file; not on the event loop
        # (stall report of 2026-12-06).  The same for each tool below.
        return await asyncio.to_thread(self._execute_sync, **kwargs)

    def _execute_sync(self, **kwargs) -> Dict[str, Any]:
        res = _resolve_card_storage()
        if not res["ok"]:
            return {"error": True, "message": res["error"]}
        storage = res["storage"]

        bound_ids: Optional[set] = None
        binding_warning: Optional[str] = None
        if kwargs.get("bound_to_current_chat"):
            bound_ids = self._bound_card_ids(res["project_id"])
            if bound_ids is None:
                # Fail open: no conversation_id is resolvable in this
                # invocation context, so we cannot filter by binding.
                # Return the unfiltered list rather than hard-erroring —
                # bound_to_current_chat is a convenience filter and should
                # not cause the whole tool call to fail.
                binding_warning = (
                    "Could not determine the current conversation_id, "
                    "so results are unfiltered (all project cards).")

        # A card bound to this chat is in scope whether or not it is in
        # the deck: task_card_stage files its cards as conversation-only
        # drafts, which the deck listing hides.  Without include_drafts the
        # model could stage a card and then be unable to find it to fix it.
        try:
            cards = storage.list(include_drafts=bound_ids is not None)
        except Exception as e:
            logger.warning(f"task_card_list failed: {e}")
            return {"error": True, "message": str(e)}

        out = []
        for c in cards:
            if bound_ids is not None and c.id not in bound_ids:
                continue
            out.append({
                "id": c.id,
                "name": c.name,
                "description": c.description,
                "root_block_type": getattr(c.root, "block_type", None),
                "conversation_only": bool(getattr(c, "draft", False)),
            })
        result = {
            "success": True,
            "count": len(out),
            "cards": out,
            "message": f"{len(out)} task card(s) in project.",
        }
        if binding_warning:
            result["warning"] = binding_warning
        return result

    @staticmethod
    def _bound_card_ids(project_id: str) -> Optional[set]:
        """Card ids bound to the current conversation, or None when no
        conversation_id is resolvable."""
        from app.context import get_conversation_id_or_none
        from app.storage.task_bindings import TaskBindingStorage
        from app.utils.paths import get_project_dir

        conv_id = get_conversation_id_or_none()
        if not conv_id:
            return None
        try:
            bindings = TaskBindingStorage(get_project_dir(project_id)).list_for_chat(conv_id)
            return {b.card_id for b in bindings}
        except Exception as e:
            logger.debug(f"task_card_list: binding lookup failed: {e}")
            return set()


# ── Tool: task_card_read ────────────────────────────────────────

class TaskCardReadInput(BaseModel):
    """Input schema for task_card_read."""
    card_id: str = Field(..., description="The id of the task card to read (from task_card_list).")
    block_id: Optional[str] = Field(
        None,
        description=("Return only this block's subtree instead of the "
                     "whole card.  Use outline=true first to find ids."),
    )
    outline: bool = Field(
        False,
        description=("Return the tree's skeleton only: id, block_type, "
                     "name, non-empty scope fields and a short preview of "
                     "the instructions per block.  Use on a large card to "
                     "find the block id to read or edit."),
    )


_PREVIEW_CHARS = 120


def _find_block(node: Dict[str, Any], block_id: str) -> Optional[Dict[str, Any]]:
    if node.get("id") == block_id:
        return node
    for child in node.get("body") or []:
        if isinstance(child, dict):
            hit = _find_block(child, block_id)
            if hit is not None:
                return hit
    return None


def _outline(node: Dict[str, Any]) -> Dict[str, Any]:
    """Skeleton of a block tree: identity, non-empty scope, text preview."""
    out: Dict[str, Any] = {
        "id": node.get("id"),
        "block_type": node.get("block_type"),
        "name": node.get("name") or "",
    }
    scope = {k: v for k, v in (node.get("scope") or {}).items() if v}
    if scope:
        out["scope"] = scope
    text = node.get("instructions") or node.get("state_context") or ""
    if text:
        out["preview"] = text[:_PREVIEW_CHARS]
    children = [_outline(c) for c in node.get("body") or []
                if isinstance(c, dict)]
    if children:
        out["children"] = children
    return out


class TaskCardReadTool(BaseMCPTool):
    """Read a task card's full definition as JSON."""

    name: str = "task_card_read"
    description: str = (
        "Read a Task Card's full definition (the block tree: task/repeat/"
        "until/parallel/state/group blocks, instructions, counts, "
        "conditions) as JSON.  Use task_card_list first to find the "
        "card_id.  On a large card, pass outline=true to list block ids "
        "and block_id to read one block's subtree.  This is the "
        "definition, not a run's results."
    )
    InputSchema = TaskCardReadInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        return await asyncio.to_thread(self._execute_sync, **kwargs)

    def _execute_sync(self, **kwargs) -> Dict[str, Any]:
        card_id = (kwargs.get("card_id") or "").strip()
        if not card_id:
            return {"error": True, "message": "card_id is required"}
        res = _resolve_card_storage()
        if not res["ok"]:
            return {"error": True, "message": res["error"]}

        try:
            card = res["storage"].get(card_id)
        except Exception as e:
            logger.warning(f"task_card_read failed: {e}")
            return {"error": True, "message": str(e)}
        if not card:
            return {"error": True,
                    "message": f"No task card with id '{card_id}' in this project."}

        dumped = card.model_dump()
        block_id = (kwargs.get("block_id") or "").strip()
        node = dumped.get("root") or {}
        if block_id:
            node = _find_block(node, block_id)
            if node is None:
                return {"error": True, "message": (
                    f"No block with id '{block_id}' in card '{card.name}'.  "
                    f"Call with outline=true to list block ids.")}
        if kwargs.get("outline"):
            return {
                "success": True, "card_id": card_id, "name": card.name,
                "outline": _outline(node),
                "message": f"Outline of task card '{card.name}' ({card_id[:8]}).",
            }
        if block_id:
            return {
                "success": True, "card_id": card_id, "name": card.name,
                "block": node,
                "message": f"Block '{block_id}' of task card '{card.name}'.",
            }
        return {
            "success": True,
            "card": dumped,
            "message": f"Task card '{card.name}' ({card_id[:8]}).",
        }


# ── Tool: task_card_write ───────────────────────────────────────

class TaskCardWriteInput(BaseModel):
    """Input schema for task_card_write."""
    card_id: str = Field(..., description="The id of the task card to update.")
    root: Optional[Dict[str, Any]] = Field(
        None,
        description=("Replacement root block tree (a JSON object with "
                     "block_type and, for non-leaf blocks, a body list). "
                     "Omit to leave the structure unchanged."),
    )
    edits: Optional[List[Dict[str, Any]]] = Field(
        None,
        description=(
            "Targeted field edits applied to the SAVED tree, instead of "
            "re-sending the whole root.  Each item is {block_id: ..., "
            "set: {field: value}} or {block_type: 'task', set: {...}} "
            "(every block of that type).  set keys are Block fields "
            "(instructions, name, repeat_count, ...) or 'scope.<field>' "
            "for any TaskScope field (skills, tools, cwd, model_tier, "
            "shell_timeout_secs, ...), or 'state_variables.<name>' to set "
            "one State variable without resending the others (null "
            "removes it).  Grants (shell_commands, writable "
            "paths) may be kept or narrowed but not widened.  id, body and "
            "block_type are structural.  Preferred for any change to a "
            "large card."),
    )
    name: Optional[str] = Field(None, description="New card name (optional).")
    description: Optional[str] = Field(None, description="New description (optional).")


class TaskCardWriteTool(BaseMCPTool):
    """Update a task card's definition (root block tree / name / description)."""

    name: str = "task_card_write"
    description: str = (
        "Update a Task Card's definition in place — replace its root block "
        "tree (to fix loop structure, instructions, counts, conditions), "
        "apply targeted 'edits' to named blocks (set instructions, counts, "
        "or any scope.<field> such as scope.skills, without re-sending the "
        "tree — prefer this to a root rewrite), and/or its name/description.  "
        "Read the card first with task_card_read (outline=true lists block "
        "ids on a large card).  For a root, blocks "
        "WITHOUT an id get one on write; explicit ids are kept, so set an "
        "id on any block another block references via sibling(\"id\").  "
        "The response carries the launch validator's findings; fix any "
        "errors before launching, as launch refuses them.  Does NOT "
        "launch the card; it edits the saved definition only."
    )
    InputSchema = TaskCardWriteInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        return await asyncio.to_thread(self._execute_sync, **kwargs)

    def _execute_sync(self, **kwargs) -> Dict[str, Any]:
        card_id = (kwargs.get("card_id") or "").strip()
        if not card_id:
            return {"error": True, "message": "card_id is required"}
        root = kwargs.get("root")
        edits = kwargs.get("edits")
        name = kwargs.get("name")
        description = kwargs.get("description")
        if root is None and edits is None and name is None and description is None:
            return {"error": True, "message": (
                "Nothing to update — provide at least one of root, edits, "
                "name, or description.")}
        if root is not None and edits is not None:
            return {"error": True, "message": (
                "Give either root (whole-tree replacement) or edits "
                "(targeted), not both.")}

        res = _resolve_card_storage()
        if not res["ok"]:
            return {"error": True, "message": res["error"]}
        storage = res["storage"]

        # Targeted edits: resolve into a replacement root against the
        # SAVED tree.  The merged tree is checked per leaf task's
        # escalation block (a grant may stay or narrow, never widen),
        # not by the whole-root exact-scope guard, which would refuse
        # every scope.<field> edit including the non-privilege ones
        # (skills, tools, model_*).  See app/utils/task_card_edits.py.
        touched = 0
        resign_required: List[str] = []
        if edits is not None:
            stored = storage.get(card_id)
            if not stored:
                return {"error": True,
                        "message": (f"No task card with id '{card_id}' "
                                    f"in this project.")}
            from app.utils.task_card_edits import (
                SIGNING_NOTE, apply_block_edits, escalation_changes,
            )
            stored_root = stored.root.model_dump()
            root, touched, problems = apply_block_edits(stored_root, edits)
            if problems:
                return {"error": True, "problems": problems,
                        "message": ("No edits applied — "
                                    + "; ".join(problems))}
            widened, resign_required = escalation_changes(stored_root, root)
            if widened:
                return {"error": True, "widened": widened,
                        "message": ("No edits applied — "
                                    + "; ".join(widened) + ".  "
                                    + SIGNING_NOTE)}

        # ── Scope-preservation guard ────────────────────────────
        # This tool's charter is text and structure; permissions are
        # deliberately outside it.  A submitted root that edits any
        # block's scope — or drops the id of a scope-bearing block,
        # which _assign_block_ids would silently re-mint — orphans
        # the signed approval keyed by (block_id, scope_hash) and
        # drops that block to the permission floor with nothing
        # saying so.  Refuse with the offenses named rather than
        # save a definition that would degrade on its next run.
        # Applies to whole-root writes only; edits were checked above.
        # See app/utils/task_card_write_guard.py.
        if root is not None and edits is None:
            stored = storage.get(card_id)
            if not stored:
                return {"error": True,
                        "message": (f"No task card with id '{card_id}' "
                                    f"in this project.")}
            from app.utils.task_card_write_guard import (
                REMEDY, find_scope_violations,
            )
            violations = find_scope_violations(
                stored.root.model_dump(), root)
            if violations:
                return {
                    "error": True,
                    "message": "Write refused — permissions would change. "
                               + REMEDY,
                    "violations": violations,
                }

        # Build the partial update.  TaskCardUpdate.model_dump(exclude_unset)
        # in storage.update means only the fields we set are applied; the
        # root (if given) is validated into a Block and gets fresh ids.
        from app.models.task_card import TaskCardUpdate
        update_fields: Dict[str, Any] = {}
        if name is not None:
            update_fields["name"] = name
        if description is not None:
            update_fields["description"] = description
        if root is not None:
            update_fields["root"] = root
        try:
            update = TaskCardUpdate(**update_fields)
        except Exception as e:
            return {"error": True,
                    "message": f"Invalid task card update: {e}"}

        try:
            card = storage.update(card_id, update)
        except Exception as e:
            logger.warning(f"task_card_write failed: {e}")
            return {"error": True, "message": str(e)}
        if not card:
            return {"error": True,
                    "message": f"No task card with id '{card_id}' in this project."}

        validation = _validation_payload(
            card.root, res["project_id"], _outer_scopes(res, card))
        if validation["ok"]:
            tail = "Re-launch it to run the new definition."
        else:
            n = len(validation["errors"])
            tail = (f"It has {n} structural error(s) and launch will "
                    f"refuse it - see 'validation' and write a corrected "
                    f"root.")
        edited = f" {touched} block(s) edited." if touched else ""
        resign = ""
        if resign_required:
            resign = (f" Block(s) {resign_required} now grant less than "
                      f"their signed approval covers and run at the "
                      f"permission floor until re-signed in the Task "
                      f"Card editor.")
        result = {
            "success": True,
            "card_id": card_id,
            "name": card.name,
            "blocks_edited": touched,
            "message": f"Task card '{card.name}' ({card_id[:8]}) updated.{edited}{resign} {tail}",
            "validation": validation,
        }
        if resign_required:
            result["resign_required"] = resign_required
        # Move this card's tile to the turn that revised it (or stage a
        # new one if the card was only run here).  Otherwise the tile stays
        # where it was first staged, possibly far up the chat, with nothing
        # saying it changed.  See app/utils/task_card_revision.py.
        try:
            from app.context import get_conversation_id_or_none
            from app.utils.paths import get_project_dir
            from app.utils.task_card_revision import place_revised_card
            placed = place_revised_card(get_project_dir(res["project_id"]),
                                        get_conversation_id_or_none(), card_id)
        except Exception as e:  # noqa: BLE001 -- the write itself succeeded
            logger.warning(f"task_card_write: tile placement failed: {e}")
            placed = None
        if placed:
            result["binding_id"] = placed["binding_id"]
            result["tile"] = placed["action"]
            result["message"] += (
                " The card's tile now sits at this point in the conversation"
                + (" with a Run button (the earlier run's tile is unchanged)."
                   if placed["action"] == "created" else
                   " and is marked revised; its old spot links here."))
        return result


# ── Tool: task_card_validate ────────────────────────────────────

class TaskCardValidateInput(BaseModel):
    """Input schema for task_card_validate."""
    root: Optional[Dict[str, Any]] = Field(
        None,
        description=("A block tree to check WITHOUT saving it — the JSON "
                     "you are about to emit in a task-card fence or pass "
                     "to task_card_write.  Give either root or card_id."),
    )
    card_id: Optional[str] = Field(
        None,
        description="Alternatively, the id of a saved card to validate.",
    )


class TaskCardValidateTool(BaseMCPTool):
    """Validate a task card block tree (saved or not) without launching."""

    name: str = "task_card_validate"
    description: str = (
        "Run the launch validator on a Task Card block tree and return its "
        "findings, without saving or launching anything.  Pass 'root' to "
        "check a tree you are about to emit in a task-card fence, or "
        "'card_id' to check a saved card.  Errors mean launch will refuse "
        "the card (e.g. a for_each source referencing a block by NAME "
        "instead of id, a task with no instructions, an unresolvable Call "
        "target); each finding carries a path and, where possible, the "
        "fix.  Call this before presenting a card so it can be corrected "
        "before anyone spends a run on it."
    )
    InputSchema = TaskCardValidateInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        return await asyncio.to_thread(self._execute_sync, **kwargs)

        return await asyncio.to_thread(self._execute_sync, **kwargs)

    def _execute_sync(self, **kwargs) -> Dict[str, Any]:
        root = kwargs.get("root")
        card_id = (kwargs.get("card_id") or "").strip()
        if root is None and not card_id:
            return {"error": True,
                    "message": "Provide either root (a block tree) or card_id."}
        res = _resolve_card_storage()
        project_id = res.get("project_id") if res["ok"] else None
        card = None
        if root is None:
            if not res["ok"]:
                return {"error": True, "message": res["error"]}
            card = res["storage"].get(card_id)
            if not card:
                return {"error": True,
                        "message": (f"No task card with id '{card_id}' "
                                    f"in this project.")}
            root = card.root
        validation = _validation_payload(root, project_id, _outer_scopes(res, card))
        if validation["ok"]:
            msg = "No structural errors; the card is launchable."
            if validation["warnings"]:
                msg += f" {len(validation['warnings'])} warning(s) to review."
        else:
            msg = (f"{len(validation['errors'])} structural error(s) - "
                   f"launch would refuse this card. Fix each finding at its "
                   f"path and validate again.")
        return {
            "success": True,
            "card_id": card_id or None,
            "message": msg,
            **validation,
        }