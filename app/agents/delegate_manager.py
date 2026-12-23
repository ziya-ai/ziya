"""
Delegate Manager — spawns, tracks, and orchestrates parallel delegate threads.

Layer 2 of the delegate orchestration system.  Given a TaskPlan (list of
DelegateSpecs with dependency edges), the manager:

  1. Creates the folder/conversation/context infrastructure
  2. Starts delegates whose dependencies are satisfied
  3. Listens for crystal_ready events to unblock downstream delegates
  4. Enforces a concurrency cap to stay below API rate limits
  5. Reports progress via an event callback (for WebSocket push in T25)

Lifecycle per delegate:
    proposed → ready → running → compacting → crystal (agreed)
                                    ↓
                                 failed (rejected)

Cross-references:
  - design/conversation-graph-tracker.md §Phase 2: Delegate Lifecycle
  - design/newux-context.md §Data Flow: Launching a TaskPlan
  - app/agents/compaction_engine.py — produces MemoryCrystals
  - app/streaming_tool_executor.py — runs individual delegate streams
"""

import asyncio
import os
import time
import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Coroutine, Dict, List, Optional, Set

from app.models.delegate import (
    DelegateBudget,
    DelegateMeta,
    DelegateSpec,
    MemoryCrystal,
    SwarmBudget,
    TaskPlan,
)
from app.models.chat import ChatCreate
from app.models.context import ContextCreate
from app.models.group import ChatGroup, ChatGroupCreate, ChatGroupUpdate
from app.utils.logging_utils import logger
from app.mcp.response_validator import sanitize_text
from app.agents.compaction_engine import CompactionEngine
from app.agents import delegate_stream_relay
from app.config.env_registry import ziya_env

# Type alias for the optional progress callback.
# Signature: async callback(plan_id, delegate_id, new_status, extra_data)
ProgressCallback = Callable[
    [str, Optional[str], str, Dict[str, Any]],
    Coroutine[Any, Any, None],
]

DEFAULT_MAX_CONCURRENCY = 8


def _resolve_delegate_skill_prompt(
    project_dir: Path, skill_id: str, project_root: Optional[str],
) -> str:
    """Return the ``[Active Skill: …]`` block for a delegate's skill, or "".

    Synchronous and slow (skill discovery plus tokenization); callers on the
    event loop run it through ``asyncio.to_thread``.
    """
    try:
        from app.storage.skills import SkillStorage
        from app.services.token_service import TokenService
        # ``workspace_path`` is the CODE root; without it SkillStorage skips
        # project discovery of file-backed SKILL.md skills (.agents/skills,
        # .ziya/skills, …) and a delegate's assigned skill silently resolves
        # to nothing.
        skill_storage = SkillStorage(
            project_dir, TokenService(),
            workspace_path=project_root or None,
        )
        skill = skill_storage.get(skill_id)
        if skill:
            from app.utils.skill_resources import skill_activation_body
            return (
                f"[Active Skill: {skill.name}]\n"
                f"{skill_activation_body(skill)}")
    except (ImportError, KeyError, AttributeError, OSError) as e:
        logger.warning(f"Could not resolve skill {skill_id}: {e}")
    return ""


class DelegateManager:
    """
    Manages the lifecycle of parallel delegate threads within a TaskPlan.

    Usage::

        manager = DelegateManager(project_id, project_dir)
        result = await manager.launch_plan("Refactor auth", "...", specs)
        # delegates run concurrently; crystal_ready fires on completion
        budget = manager.get_swarm_budget(result["plan_id"])
    """

    def __init__(
        self,
        project_id: str,
        project_dir: Path,
        *,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    ):
        self.project_id = project_id
        self.project_dir = project_dir
        self.max_concurrency = max_concurrency

        # plan_id → TaskPlan metadata
        self._plans: Dict[str, TaskPlan] = {}
        # plan_id → { delegate_id → current_status }
        self._statuses: Dict[str, Dict[str, str]] = {}
        # plan_id → { delegate_id → MemoryCrystal }
        self._crystals: Dict[str, Dict[str, MemoryCrystal]] = {}
        # plan_id → set of currently-running delegate_ids
        self._running: Dict[str, Set[str]] = {}
        # plan_id → { delegate_id → asyncio.Task }
        self._tasks: Dict[str, Dict[str, asyncio.Task]] = {}
        # plan_id → progress callback
        self._callbacks: Dict[str, Optional[ProgressCallback]] = {}

        self._semaphore = asyncio.Semaphore(max_concurrency)
        # Serializes all file mutations: _groups.json writes, individual
        # chat JSON writes, and swarm task list mutations.  RLock so
        # nested calls (e.g. swarm tool → _persist_plan) don't deadlock.
        self._persist_lock = threading.RLock()

        self._group_to_plan: Dict[str, str] = {}
        self.compaction_engine = CompactionEngine()
        self._checkpoints: Dict[str, Any] = {}
        self._last_scratch_gc: float = 0.0
        # Timestamp of last access per plan, for stale-plan eviction
        self._plan_last_accessed: Dict[str, float] = {}

    def rehydrate(self) -> int:
        """Rebuild in-memory state from persisted ChatGroup/Chat data.

        Called once after construction (in get_delegate_manager) to recover
        plans that survived a server restart.  Delegates that were 'running'
        get marked 'interrupted' since their asyncio Tasks are gone.

        Returns the number of plans recovered.
        """
        gs = self._get_group_storage()
        cs = self._get_chat_storage()
        recovered = 0

        for group in gs.list():
            tp_raw = group.taskPlan
            if not tp_raw:
                continue

            try:
                plan = TaskPlan(**tp_raw) if isinstance(tp_raw, dict) else tp_raw
            except (TypeError, ValueError, KeyError) as exc:
                logger.warning(f"♻️  Skipping group {group.id}: bad TaskPlan data: {exc}")
                continue

            # Skip fully terminal plans — nothing to rehydrate or recover
            if plan.status in ("completed", "cancelled"):
                continue

            # Plans that were "running" at shutdown are now stale — mark
            # them completed_partial.  Fall through to rehydrate them
            # into memory so the recovery API can retry/skip/cancel.
            if plan.status == "running":
                plan.status = "completed_partial"
                self._patch_group_task_plan(group.id, plan)

            # Derive a stable plan_id from the orchestrator's DelegateMeta,
            # falling back to the group id.
            plan_id = None
            chats = cs.list(group_id=group.id)
            for chat in chats:
                dm = chat.delegateMeta
                if isinstance(dm, dict) and dm.get("plan_id"):
                    plan_id = dm["plan_id"]
                    break
                elif hasattr(dm, "plan_id") and dm.plan_id:
                    plan_id = dm.plan_id
                    break

            if not plan_id:
                plan_id = group.id  # fallback — won't match old tasks but keeps it addressable

            self._plans[plan_id] = plan
            self._group_to_plan[group.id] = plan_id
            self._statuses[plan_id] = {}
            self._crystals[plan_id] = {}
            self._running[plan_id] = set()
            self._tasks[plan_id] = {}
            self._callbacks[plan_id] = None

            for chat in chats:
                dm = chat.delegateMeta
                if not dm:
                    continue
                dm_dict = dm if isinstance(dm, dict) else dm.model_dump()
                did = dm_dict.get("delegate_id")
                if not did:
                    continue

                status = dm_dict.get("status", "proposed")
                # Delegates that were mid-flight are now interrupted
                if status in ("running", "compacting"):
                    status = "interrupted"
                    self._patch_chat_status(chat.id, "interrupted")

                self._statuses[plan_id][did] = status
                crystal_raw = dm_dict.get("crystal")
                if crystal_raw and status == "crystal":
                    try:
                        crystal = MemoryCrystal(**crystal_raw) if isinstance(crystal_raw, dict) else crystal_raw
                        self._crystals[plan_id][did] = crystal
                    except (TypeError, ValueError, KeyError) as e:
                        logger.error(
                            f"💎 Crystal rehydration failed for delegate {did} "
                            f"in plan {plan_id[:8]}: {e}"
                        )
                        # Status says "crystal" but we have no crystal object.
                        # Mark degraded so downstream delegates are aware.
                        self._statuses[plan_id][did] = "crystal_degraded"

            recovered += 1
            logger.info(
                f"♻️  Rehydrated plan {plan.name!r} ({plan_id[:8]}) — "
                f"{len(self._statuses[plan_id])} delegates, "
                f"{sum(1 for s in self._statuses[plan_id].values() if s == 'crystal')} crystals"
                + (
                    f", {sum(1 for s in self._statuses[plan_id].values() if s == 'crystal_degraded')} degraded"
                    if any(s == "crystal_degraded" for s in self._statuses[plan_id].values()) else ""
                )
            )

        return recovered

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def launch_subplan(
        self,
        name: str,
        description: str,
        delegate_specs: List[DelegateSpec],
        *,
        source_conversation_id: Optional[str] = None,
        parent_plan_id: Optional[str] = None,
        parent_delegate_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Launch a sub-plan from within a running delegate.

        Wraps launch_plan with parent linkage. When the sub-plan completes,
        _on_subplan_complete rolls the result up to the parent plan.
        """
        result = await self.launch_plan(
            name=name,
            description=description,
            delegate_specs=delegate_specs,
            source_conversation_id=source_conversation_id,
        )

        # Patch parent linkage onto the sub-plan's TaskPlan
        sub_plan_id = result["plan_id"]
        sub_plan = self._plans.get(sub_plan_id)
        if sub_plan:
            sub_plan.parent_plan_id = parent_plan_id
            sub_plan.parent_delegate_id = parent_delegate_id
            self._persist_plan(sub_plan_id)

        # Register the sub-plan on the parent so _is_plan_complete
        # waits for it before declaring the parent done.
        if parent_plan_id:
            parent = self._plans.get(parent_plan_id)
            if parent:
                if not hasattr(parent, 'pending_subplan_ids'):
                    parent.pending_subplan_ids = set()
                parent.pending_subplan_ids.add(sub_plan_id)
                self._persist_plan(parent_plan_id)

        return result

    async def launch_plan(
        self,
        name: str,
        description: str,
        delegate_specs: List[DelegateSpec],
        *,
        source_conversation_id: Optional[str] = None,
        on_progress: Optional[ProgressCallback] = None,
    ) -> Dict[str, Any]:
        """
        Create infrastructure and start a TaskPlan.

        Returns dict with plan_id, group_id, orchestrator_id,
        conversation_ids, and context_ids.
        """
        plan_id = str(uuid.uuid4())
        now = time.time()

        # 1. Create folder (ChatGroup) with TaskPlan metadata
        group_storage = self._get_group_storage()
        group = group_storage.create(ChatGroupCreate(
            name=f"⚡ {name}",
            projectId=self.project_id,
        ))
        group_id = group.id

        task_plan = TaskPlan(
            name=name,
            description=description,
            delegate_specs=delegate_specs,
            status="running",
            created_at=now,
            source_conversation_id=source_conversation_id,
        )
        self._patch_group_task_plan(group_id, task_plan)

        # 2. Create orchestrator conversation
        chat_storage = self._get_chat_storage()
        orch_chat = chat_storage.create(ChatCreate(
            groupId=group_id,
            title=f"🎯 Orchestrator — {name}",
        ))
        orchestrator_id = orch_chat.id
        self._patch_chat_delegate_meta(orchestrator_id, DelegateMeta(
            role="orchestrator",
            plan_id=plan_id,
            status="running",
        ))
        task_plan.orchestrator_id = orchestrator_id

        # Post the initial orchestrator message describing the plan
        delegate_names = ", ".join(f"{s.emoji} {s.name}" for s in delegate_specs)
        orch_intro = (
            f"**orchestrator → all:** Launching {len(delegate_specs)} delegates "
            f"for *{name}*\n\n"
            f"Delegates: {delegate_names}\n\n"
            f"Description: {description}\n\n"
            f"---"
        )
        self._persist_delegate_message(orchestrator_id, "assistant", orch_intro)

        # 3. Create per-delegate conversations and contexts
        conversation_ids: Dict[str, str] = {}
        context_ids: Dict[str, str] = {}

        for spec in delegate_specs:
            ctx_id = None
            # 3a. Scoped Context for the delegate's files
            if spec.files:
                # Reuse existing delegate context with same name to avoid duplicates
                ctx_storage = self._get_context_storage(spec.project_root)
                ctx_name = f"[D] {spec.name}"
                existing = next(
                    (c for c in ctx_storage.list() if c.name == ctx_name),
                    None,
                )
                ctx = existing or ctx_storage.create(ContextCreate(
                    name=ctx_name,
                    files=spec.files,
                ))
                ctx_id = ctx.id
                context_ids[spec.delegate_id] = ctx_id

            # 3b. Delegate Chat
            d_chat = chat_storage.create(ChatCreate(
                groupId=group_id,
                title=f"{spec.emoji} {spec.name}",
                contextIds=[ctx_id] if ctx_id else [],
                skillIds=[spec.skill_id] if spec.skill_id else [],
            ))
            conversation_ids[spec.delegate_id] = d_chat.id
            spec.conversation_id = d_chat.id

            self._patch_chat_delegate_meta(d_chat.id, DelegateMeta(
                role="delegate",
                plan_id=plan_id,
                delegate_id=spec.delegate_id,
                delegate_spec=spec,
                status="proposed",
                context_id=ctx_id,
                skill_id=spec.skill_id,
            ))

        # 3c. Post each delegate's task assignment to the orchestrator
        for spec in delegate_specs:
            deps_md = ""
            if spec.dependencies:
                dep_names = []
                for dep_id in spec.dependencies:
                    dep_spec = self._find_spec(task_plan, dep_id)
                    dep_names.append(f"{dep_spec.emoji} {dep_spec.name}" if dep_spec else dep_id)
                deps_md = f"\nWaits for: {', '.join(dep_names)}"

            files_md = ""
            if spec.files:
                files_md = f"\nFiles: {', '.join(f'`{f}`' for f in spec.files[:8])}"
                if len(spec.files) > 8:
                    files_md += f" (+{len(spec.files) - 8} more)"

            task_msg = (
                f"**orchestrator → {spec.emoji} {spec.name}:** "
                f"{spec.scope}"
                f"{files_md}"
                f"{deps_md}"
            )
            self._persist_delegate_message(orchestrator_id, "assistant", task_msg)

        # 4. Initialise tracking state
        # Seed the shared task list from delegate specs
        from app.models.delegate import SwarmTask
        task_plan.task_list = [
            SwarmTask(
                task_id=f"st_{spec.delegate_id}",
                title=spec.name,
                status="open",
                created_at=now,
            )
            for spec in delegate_specs
        ]

        self._plans[plan_id] = task_plan
        self._statuses[plan_id] = {
            s.delegate_id: "proposed" for s in delegate_specs
        }
        self._crystals[plan_id] = {}
        self._running[plan_id] = set()
        self._tasks[plan_id] = {}
        self._callbacks[plan_id] = on_progress

        self._patch_group_task_plan(group_id, task_plan)
        self._group_to_plan[group_id] = plan_id

        # 5. Start ready delegates
        await self._resolve_and_start(plan_id)

        logger.info(
            f"🚀 TaskPlan launched: {name} — "
            f"{len(delegate_specs)} delegates, plan_id={plan_id[:8]}"
        )

        return {
            "plan_id": plan_id,
            "group_id": group_id,
            "orchestrator_id": orchestrator_id,
            "conversation_ids": conversation_ids,
            "context_ids": context_ids,
        }

    async def on_crystal_ready(
        self, plan_id: str, delegate_id: str, crystal: MemoryCrystal,
    ) -> None:
        """Handle crystal_ready from CompactionEngine."""
        if plan_id not in self._plans:
            logger.warning(f"💎 Crystal for unknown plan {plan_id[:8]}")
            return

        # Auto-complete this delegate's entry on the shared task list
        plan = self._plans[plan_id]
        for t in plan.task_list:
            if t.task_id == f"st_{delegate_id}" and t.status != "done":
                t.status = "done"
                t.summary = crystal.summary[:300] if crystal.summary else "Completed"
                t.completed_at = time.time()
                break

        logger.info(
            f"💎 Crystal ready: {delegate_id} ({plan_id[:8]}) "
            f"{crystal.original_tokens:,} → {crystal.crystal_tokens:,} tokens"
        )

        self._statuses[plan_id][delegate_id] = "crystal"
        self._crystals[plan_id][delegate_id] = crystal
        self._running[plan_id].discard(delegate_id)

        # Persist crystal on the Chat
        plan = self._plans[plan_id]
        spec = self._find_spec(plan, delegate_id)
        if spec and spec.conversation_id:
            self._patch_chat_crystal(spec.conversation_id, crystal)

        plan.crystals.append(crystal)
        self._persist_plan(plan_id)

        # Post crystal arrival to orchestrator conversation as a background
        # task. Synthesis reads self._crystals directly, so this does not
        # need to complete before the plan-completion check below.
        if plan.orchestrator_id:
            asyncio.create_task(
                self._orchestrator_receive_crystal(plan_id, delegate_id, crystal),
                name=f"orch-recv-{delegate_id[:8]}",
            )

        # T39: Retroactive review (non-blocking background task)
        asyncio.create_task(
            self._background_retroactive_review(plan_id, delegate_id, crystal),
            name=f"retro-{delegate_id[:8]}",
        )

        await self._emit(plan_id, delegate_id, "crystal", {
            "crystal_tokens": crystal.crystal_tokens,
            "original_tokens": crystal.original_tokens,
        })

        # Post incremental progress for every crystal including the last one.
        # Previously this was only in the else branch, so the Nth crystal's
        # progress update was silently dropped when the plan completed.
        self._post_progress_to_source(plan_id, delegate_id, crystal)

        if self._is_plan_complete(plan_id):
            # Distinguish clean completion from partial failure
            statuses = self._statuses[plan_id]
            has_failures = any(s == "failed" for s in statuses.values())
            plan.status = "completed_partial" if has_failures else "completed"
            plan.completed_at = time.time()
            self._persist_plan(plan_id)
            synthesis = await self._orchestrator_final_synthesis(plan_id)
            self._post_completion_to_source(plan_id, synthesis)
            # Signal the orchestrator's WebSocket that the stream is done
            if plan.orchestrator_id:
                await delegate_stream_relay.push(
                    plan.orchestrator_id, {"type": "stream_end"}
                )
            await self._emit(plan_id, None, "plan_completed", {
                "total_delegates": len(plan.delegate_specs),
                "total_crystals": len(self._crystals[plan_id]),
            })
            logger.info(f"✅ TaskPlan complete: {plan.name} ({plan_id[:8]})")

            # Free in-memory state (plans, statuses, crystals, tasks, etc.)
            # and scratch files for completed plans
            self.cleanup_plan(plan_id)
            logger.info(f"🗑️ Auto-cleaned in-memory state and scratch for plan {plan_id[:8]}")

            # Periodic GC: check for stale scratch dirs every 30 minutes
            now = time.time()
            if now - self._last_scratch_gc > 1800:
                self._last_scratch_gc = now
                try:
                    from app.agents.swarm_scratch import get_scratch_manager
                    scratch = get_scratch_manager(str(self.project_dir.parent))
                    scratch.gc_stale_tasks(max_age_hours=48)
                except (ImportError, OSError, RuntimeError) as exc:
                    logger.debug(f"Periodic scratch GC: {exc}")

            # If this is a sub-plan, roll results up to the parent
            await self._on_subplan_complete(plan_id)
        else:
            await self._resolve_and_start(plan_id)

    async def on_delegate_failed(
        self, plan_id: str, delegate_id: str, error: str,
    ) -> None:

        logger.error(f"❌ Delegate failed: {delegate_id} — {error}")
        self._statuses[plan_id][delegate_id] = "failed"
        self._running[plan_id].discard(delegate_id)

        # Mark on shared task list so other delegates see the failure
        plan = self._plans[plan_id]
        for t in plan.task_list:
            if t.task_id == f"st_{delegate_id}" and t.status != "done":
                t.status = "blocked"
                t.summary = f"Failed: {error[:100]}"
                break

        # Persist error to Chat so user can see why it failed
        spec = self._find_spec(plan, delegate_id)
        if spec and spec.conversation_id:
            self._persist_delegate_message(
                spec.conversation_id, "assistant",
                f"❌ **Delegate failed:** {error}"
            )
            self._patch_chat_status(spec.conversation_id, "failed")

        self._persist_plan(plan_id)
        await self._emit(plan_id, delegate_id, "failed", {"error": error})
        await self._resolve_and_start(plan_id)

    async def _background_retroactive_review(
        self, plan_id: str, delegate_id: str, crystal: MemoryCrystal,
    ) -> None:
        """Check if any late-answered questions affect this crystal.

        Placeholder — full implementation requires tracking open questions
        per delegate.  See design/conversation-graph-tracker.md §Retroactive Review.
        """
        # When open_question tracking is implemented, evaluate whether
        # this crystal's work is compatible with late answers.
        # Returns: 'preserved' | 'extended' | 'discarded'
        logger.debug(
            f"🔄 Retroactive review for {delegate_id[:8]} — "
            f"no open questions tracked yet, skipping"
        )

    def get_plan_status(self, plan_id: str) -> Optional[Dict[str, Any]]:
        """Get current status of a TaskPlan and all delegates."""
        if plan_id not in self._plans:
            return None

        plan = self._plans[plan_id]

        # Opportunistic stall detection: if a delegate has been 'running'
        # with no checkpoint progress and no active sub-plans, flag it.
        statuses = self._statuses.get(plan_id, {})
        for did, st in statuses.items():
            if st != "running":
                continue
            # Skip if delegate has active children
            if self._has_active_subplans(plan_id, did):
                continue
            # Check last checkpoint or stream start time
            cp = self._get_checkpoint(plan_id, did)
            last_activity = cp["ts"] if cp else plan.created_at or 0
            silent_secs = time.time() - last_activity
            # Only flag if no progress for a very long time AND no children
            if silent_secs > 600:  # 10 minutes, no sub-plans
                logger.warning(
                    f"⏰ Delegate {did[:8]} silent for {int(silent_secs)}s "
                    f"with no active sub-plans — may be stalled"
                )
                statuses[did] = "stalled"
                self._persist_plan(plan_id)

        statuses = self._statuses.get(plan_id, {})
        needs_attention = [
            did for did, st in statuses.items()
            if st in ("failed", "interrupted")
        ]
        return {
            "plan_id": plan_id,
            "name": plan.name,
            "status": plan.status,
            "delegates": {
                did: {
                    "status": st,
                    "has_crystal": did in self._crystals.get(plan_id, {}),
                }
                for did, st in statuses.items()
            },
            "running_count": len(self._running.get(plan_id, set())),
            "crystal_count": len(self._crystals.get(plan_id, {})),
            "total_delegates": len(plan.delegate_specs),
            "needs_attention": needs_attention,
            "task_list": [t.model_dump() for t in plan.task_list],
        }

    def get_swarm_budget(self, plan_id: str) -> Optional[SwarmBudget]:
        """Build a SwarmBudget snapshot for a TaskPlan."""
        if plan_id not in self._plans:
            return None

        plan = self._plans[plan_id]
        statuses = self._statuses[plan_id]
        crystals = self._crystals.get(plan_id, {})
        delegates: Dict[str, DelegateBudget] = {}
        total_active = 0
        total_freed = 0
        for spec in plan.delegate_specs:
            did = spec.delegate_id
            crystal = crystals.get(did)
            budget = DelegateBudget(status=statuses.get(did, "proposed"))
            if crystal:
                budget.original_tokens = crystal.original_tokens
                budget.active_tokens = crystal.crystal_tokens
                total_freed += crystal.original_tokens - crystal.crystal_tokens
            delegates[did] = budget
            total_active += budget.active_tokens
        return SwarmBudget(
            delegates=delegates,
            total_active=total_active,
            total_freed=total_freed,
        )

    async def retry_delegate(
        self, plan_id: str, delegate_id: str
    ) -> Dict[str, Any]:
        """Reset a failed/interrupted delegate and restart it.

        The delegate's status is set back to 'proposed' so that
        ``_resolve_and_start`` will pick it up if deps are met.
        Downstream delegates that were cascade-failed are also
        reset to 'proposed' so they get a second chance.
        """
        if plan_id not in self._plans:
            raise ValueError(f"Unknown plan: {plan_id}")

        statuses = self._statuses[plan_id]
        current = statuses.get(delegate_id)
        if current not in ("failed", "interrupted"):
            raise ValueError(
                f"Delegate {delegate_id} is '{current}', not retryable "
                f"(must be 'failed' or 'interrupted')"
            )

        # Reset this delegate
        statuses[delegate_id] = "proposed"
        spec = self._find_spec(self._plans[plan_id], delegate_id)
        if spec and spec.conversation_id:
            self._patch_chat_status(spec.conversation_id, "proposed")

        # Transition plan back to running so polling resumes and
        # _resolve_and_start can launch the re-queued delegate.
        plan = self._plans[plan_id]
        if plan.status in ("completed_partial",):
            plan.status = "running"
            logger.info(f"♻️  Plan {plan.name!r} transitioned back to 'running' for retry")

        # Also reset any downstream delegates that cascade-failed
        plan = self._plans[plan_id]
        for s in plan.delegate_specs:
            if delegate_id in s.dependencies and statuses.get(s.delegate_id) == "failed":
                statuses[s.delegate_id] = "proposed"
                if s.conversation_id:
                    self._patch_chat_status(s.conversation_id, "proposed")

        await self._resolve_and_start(plan_id)
        self._persist_plan(plan_id)
        return {"retried": delegate_id, "status": statuses.get(delegate_id, "proposed")}

    async def promote_to_stub_crystal(
        self, plan_id: str, delegate_id: str,
    ) -> Dict[str, Any]:
        """Promote a failed delegate to a stub crystal to unblock downstream.

        Creates a minimal MemoryCrystal marking the delegate as 'completed
        via manual promotion' and triggers the normal crystal cascade so
        downstream delegates can proceed.
        """
        statuses = self._statuses.get(plan_id, {})
        current = statuses.get(delegate_id)
        if current not in ("failed", "interrupted"):
            raise ValueError(
                f"Delegate {delegate_id} has status '{current}' "
                f"(must be 'failed' or 'interrupted' to promote)"
            )

        plan = self._plans.get(plan_id)
        spec = self._find_spec(plan, delegate_id) if plan else None
        name = spec.name if spec else delegate_id

        stub = MemoryCrystal(
            delegate_id=delegate_id,
            task=name,
            summary=f"[Stub crystal] {name} was manually promoted to unblock downstream delegates.",
            files_changed=[],
            decisions=[f"Delegate '{name}' failed and was promoted to stub crystal"],
            original_tokens=0,
            crystal_tokens=0,
            created_at=time.time(),
        )

        await self.on_crystal_ready(plan_id, delegate_id, stub)
        return {"promoted": delegate_id, "status": "crystal"}

    def get_crystal(
        self, plan_id: str, delegate_id: str
    ) -> Optional[MemoryCrystal]:
        """Retrieve a stored crystal."""
        return self._crystals.get(plan_id, {}).get(delegate_id)

    def get_upstream_crystals(
        self, plan_id: str, delegate_id: str
    ) -> List[MemoryCrystal]:
        """Get crystals from this delegate's dependency chain."""
        if plan_id not in self._plans:
            return []
        spec = self._find_spec(self._plans[plan_id], delegate_id)
        if not spec:
            return []
        crystals = self._crystals.get(plan_id, {})
        return [crystals[d] for d in spec.dependencies if d in crystals]

    # ------------------------------------------------------------------
    # Internal: readiness resolution and execution
    # ------------------------------------------------------------------

    async def _resolve_and_start(self, plan_id: str) -> None:
        """Mark ready delegates and start them up to concurrency cap."""
        plan = self._plans[plan_id]
        statuses = self._statuses[plan_id]
        newly_ready: List[DelegateSpec] = []

        for spec in plan.delegate_specs:
            did = spec.delegate_id
            if statuses.get(did) != "proposed":
                continue
            # A dependency is satisfied if it produced a crystal.
            # A failed dependency means this delegate can never run.
            deps_met = all(
                statuses.get(dep) in ("crystal", "crystal_degraded", "failed") for dep in spec.dependencies
            )
            if deps_met:
                # Only actually run if all deps succeeded
                all_deps_crystal = all(
                    statuses.get(dep) in ("crystal", "crystal_degraded") for dep in spec.dependencies
                )
                if all_deps_crystal:
                    statuses[did] = "ready"
                    newly_ready.append(spec)
                    logger.info(f"📋 Delegate ready: {spec.name} ({did[:8]})")
                else:
                    # At least one dep failed — cascade the failure
                    statuses[did] = "failed"
                    if spec.conversation_id:
                        self._patch_chat_status(spec.conversation_id, "failed")
                    await self._emit(plan_id, did, "failed", {
                        "error": "Upstream dependency failed",
                    })
                    logger.warning(
                        f"⛔ Delegate {spec.name} ({did[:8]}) failed: upstream dependency failed"
                    )

        for spec in newly_ready:
            await self._start_delegate(plan_id, spec)

    async def _start_delegate(
        self, plan_id: str, spec: DelegateSpec
    ) -> None:
        """Acquire a concurrency slot and launch a delegate Task."""
        did = spec.delegate_id
        if did in self._running.get(plan_id, set()):
            return

        self._statuses[plan_id][did] = "running"
        self._running[plan_id].add(did)
        if spec.conversation_id:
            self._patch_chat_status(spec.conversation_id, "running")
        await self._emit(plan_id, did, "running", {"name": spec.name})

        task = asyncio.create_task(
            self._run_delegate(plan_id, spec),
            name=f"delegate-{did[:8]}",
        )
        self._tasks.setdefault(plan_id, {})[did] = task
        logger.info(
            f"▶️  Delegate started: {spec.name} ({did[:8]}) "
            f"[{len(self._running[plan_id])}/{self.max_concurrency} slots]"
        )

    async def _run_delegate(
        self, plan_id: str, spec: DelegateSpec
    ) -> None:
        """Execute a delegate's stream_with_tools loop under semaphore."""
        did = spec.delegate_id
        # Build messages and persist user prompt BEFORE semaphore so
        # the conversation shows the task even while queued.
        messages = self._build_delegate_messages(plan_id, spec)
        logger.info(
            f"🤖 Running delegate {spec.name} ({did[:8]}) "
            f"with {len(messages)} message(s)"
        )

        # Persist user prompt immediately
        if spec.conversation_id and messages:
            self._persist_delegate_message(
                spec.conversation_id, "human", messages[0].get("content", "")
            )

        checkpoints: list = []
        _CHECKPOINT_INTERVAL = 4000  # chars between interim snapshots
        accumulated = ""
        # Prose-only accumulator: model text without tool call artifacts.
        prose_only = ""
        crystal_from_stream: Optional[MemoryCrystal] = None
        streaming_msg_id: Optional[str] = None
        stream_failed = False

        try:
            async with self._semaphore:
                _last_flush_len = 0
                _FLUSH_INTERVAL = 2000  # chars between disk flushes

                async for chunk in self._create_delegate_stream(
                    spec, messages, plan_id
                ):
                    ctype = chunk.get("type")
                    if ctype == "text":
                        accumulated += chunk.get("content", "")
                        prose_only += chunk.get("content", "")
                        await delegate_stream_relay.push(
                            spec.conversation_id or did, chunk
                        )
                        if len(accumulated) - _last_flush_len >= _FLUSH_INTERVAL:
                            _last_flush_len = len(accumulated)
                            streaming_msg_id = self._update_delegate_assistant_message(
                                spec.conversation_id,
                                accumulated,
                                msg_id=streaming_msg_id,
                            )
                        # Progressive checkpoint: snapshot findings at regular
                        # content thresholds so partial work survives crashes.
                        cp_threshold = (len(checkpoints) + 1) * _CHECKPOINT_INTERVAL
                        if len(accumulated) >= cp_threshold:
                            checkpoints.append({
                                "chars": len(accumulated),
                                "ts": time.time(),
                                "snippet": accumulated[-500:],
                            })
                            self._persist_checkpoint(
                                plan_id, did, accumulated, checkpoints
                            )
                    elif ctype == "tool_start":
                        header = chunk.get("display_header", chunk.get("tool_name", "tool"))
                        tool_nm = chunk.get("tool_name", "")
                        if not tool_nm.startswith("swarm_"):
                            accumulated += f"\n\n🔧 **{header}**\n"
                        await delegate_stream_relay.push(
                            spec.conversation_id or did, chunk
                        )
                    elif ctype == "tool_display":
                        result = chunk.get("result", "")
                        tool_nm = chunk.get("tool_name", "")
                        if result and not tool_nm.startswith("swarm_"):
                            accumulated += f"\n```\n{result[:2000]}\n```\n"
                        await delegate_stream_relay.push(
                            spec.conversation_id or did, chunk
                        )
                    elif ctype == "crystal_ready":
                        cd = chunk.get("crystal")
                        if cd:
                            crystal_from_stream = MemoryCrystal(**cd)
                    elif ctype == "error":
                        await self.on_delegate_failed(
                            plan_id, did, chunk.get("content", "Unknown")
                        )
                        stream_failed = True
                        break
                    elif ctype == "stream_end":
                        await delegate_stream_relay.push(
                            spec.conversation_id or did,
                            {"type": "stream_end"}
                        )
                        break
                    elif ctype in ("processing", "iteration_continue"):
                        await delegate_stream_relay.push(
                            spec.conversation_id or did, chunk
                        )
            # -- semaphore released here --

            if stream_failed:
                return

            # Phase 2: Post-stream work (no semaphore held)
            if spec.conversation_id and accumulated.strip():
                self._update_delegate_assistant_message(
                    spec.conversation_id,
                    accumulated,
                    msg_id=streaming_msg_id,
                )
                logger.info(f"💬 Final persist: {len(accumulated)} chars to delegate {did[:8]}")

            if crystal_from_stream:
                await self.on_crystal_ready(
                    plan_id, did, crystal_from_stream
                )
            else:
                # Build a substantive stub crystal from the accumulated
                # text so downstream coordinators/verifiers get enough
                # context to understand what was accomplished.
                import re as _re
                from app.models.delegate import FileChange

                _file_paths = list(dict.fromkeys(
                    _re.findall(
                        r'(?:diff --git a/\S+ b/|file write: |file read: )(\S+)',
                        accumulated,
                    )
                ))[:20]
                _files_changed = [
                    FileChange(path=p, action="modified")
                    for p in _file_paths
                ]

                _decisions: list[str] = []
                for _pat in [
                    r'(?:I (?:decided|chose|opted) to .+?)(?:\.\s)',
                    r'(?:Key (?:decision|change|finding): .+?)(?:\.\s)',
                ]:
                    _decisions.extend(
                        _re.findall(_pat, accumulated, _re.IGNORECASE)[:3]
                    )
                _decisions = _decisions[:5]

                # Use prose_only (model text without tool artifacts) for the
                # summary.  Fall back to accumulated if model produced no prose.
                _summary_source = prose_only.strip() or accumulated
                _summary_limit = min(len(_summary_source), 2000)
                _stub_summary = f"Completed: {spec.name}.\n\n"
                _stub_summary += self._clean_crystal_summary(_summary_source[:_summary_limit])
                if len(_summary_source) > _summary_limit:
                    _stub_summary += (
                        f"\n\n[...truncated, {len(_summary_source) - _summary_limit}"
                        f" chars omitted]"
                    )

                stub = MemoryCrystal(
                    delegate_id=did,
                    task=spec.name,
                    summary=_stub_summary,
                    files_changed=_files_changed,
                    decisions=_decisions,
                    original_tokens=len(accumulated) // 4,
                    crystal_tokens=max(50, len(_stub_summary) // 4),
                    created_at=time.time(),
                    )
                logger.warning(
                    f"⚠️ Stub crystal for {spec.name} ({did[:8]}): "
                    f"{len(_stub_summary):,} char summary, "
                    f"{len(_files_changed)} files, "
                    f"{len(_decisions)} decisions "
                    f"(autocompaction did not produce a crystal)"
                )
                await self.on_crystal_ready(plan_id, did, stub)

        except asyncio.CancelledError:
            logger.warning(f"🛑 Delegate cancelled: {spec.name}")
            await self.on_delegate_failed(plan_id, did, "Cancelled by user")
        except Exception as exc:  # Intentionally broad: delegate stream can raise any API/transport/tool error
            logger.error(
                f"❌ Delegate error: {spec.name} — {exc}", exc_info=True
            )
            rescued = await self._attempt_rescue(plan_id, spec, accumulated, checkpoints)
            if not rescued:
                await self.on_delegate_failed(plan_id, did, str(exc))
        except BaseException as exc:  # noqa: BLE001 — narrowed to infra faults below
            # ServiceInfraError is a BaseException; without this the delegate
            # task died and the delegate stayed "running" in the plan.
            if not getattr(exc, "infra_kind", ""):
                raise
            logger.error(f"❌ Delegate outage: {spec.name} — {exc}")
            await self.on_delegate_failed(plan_id, did, str(exc))

    def _build_delegate_messages(
        self, plan_id: str, spec: DelegateSpec
    ) -> List[Dict[str, Any]]:
        """Build initial messages including upstream crystal context.

        CWE-345 (indirect prompt injection): spec.name/scope/files can
        originate from a ``delegate-tasks`` fenced block that a compromised/
        adversarial document caused the model to reproduce verbatim, rather
        than from the model's own deliberate orchestration — only structural
        JSON validation is applied client-side (DelegateLaunchButton.tsx) and
        server-side (LaunchDelegatesRequest), neither of which inspects
        content. Sanitizing here — the single point where every delegate
        spec (initial launch AND rescue-continuation, since rescue builds a
        new DelegateSpec that flows back through this same method) becomes
        LLM instruction text — covers both entry paths without duplicating
        the call at each spec-construction site.
        """
        safe_name = sanitize_text(spec.name)
        safe_scope = sanitize_text(spec.scope)
        parts: List[str] = []

        # Provide a dedicated scratch directory for this delegate
        from app.agents.swarm_scratch import get_scratch_manager
        scratch = get_scratch_manager(str(self.project_dir.parent))
        scratch_path = scratch.get_relative_delegate_path(plan_id, spec.delegate_id)
        scratch.get_delegate_dir(plan_id, spec.delegate_id)  # ensure it exists

        upstream = self.get_upstream_crystals(plan_id, spec.delegate_id)
        if upstream:
            crystal_ctx = "\n\n".join(
                f"## Prior work: {c.task}\n"
                f"{c.summary}\n"
                f"Files changed: {', '.join(fc.path for fc in c.files_changed)}\n"
                f"Key decisions: {'; '.join(c.decisions[:3])}"
                for c in upstream
            )
            parts.append(
                "The following delegate tasks have already been completed. "
                f"Use their results as context:\n\n{crystal_ctx}"
            )

        # Include current shared task list snapshot
        plan = self._plans.get(plan_id)
        if plan and plan.task_list:
            task_lines = []
            for t in plan.task_list:
                marker = {"open": "○", "claimed": "◉", "done": "✓", "blocked": "✗"}.get(t.status, "?")
                claimed = f" (claimed: {t.claimed_by})" if t.claimed_by else ""
                done_note = f" — {t.summary}" if t.summary else ""
                task_lines.append(f"  {marker} [{t.task_id}] {t.title}{claimed}{done_note}")
            parts.append(
                "## Shared Task List\n"
                "Other delegates can see and update this list. "
                "Use swarm_task_list to refresh, swarm_claim_task to claim work, "
                "swarm_complete_task when done, swarm_add_task for discovered work.\n\n"
                + "\n".join(task_lines)
            )

        parts.append(
            f"Your task: {safe_name}\n\n"
            f"Scope: {safe_scope}\n\n"
            "Work within the files listed in your context.\n\n"
            "## Scratch Directory\n"
            f"Your dedicated scratch space is `{scratch_path}/`. "
            "Use file_write to save notes, intermediate results, or state "
            "tracking files there. This directory is automatically cleaned "
            "up when the task plan completes.\n\n"
            "## Coordination Tools\n"
            "You have access to swarm coordination tools for working "
            "with other delegates running in parallel:\n"
            "- **swarm_task_list** — see what others are doing/have done\n"
            "- **swarm_claim_task** — claim a task so others skip it\n"
            "- **swarm_complete_task** — mark your task done with a summary\n"
            "- **swarm_add_task** — register discovered work for others\n"
            "- **swarm_note** — broadcast a note to the orchestrator and all delegates\n"
            "- **swarm_query_crystal** — read completed results from other delegates\n"
            "- **swarm_read_log** — read recent orchestrator messages and delegate notes\n"
            "- **swarm_request_delegate** — request a new delegate for large discovered work\n\n"
            "Before starting work, check swarm_task_list to see current state. "
            "Claim your task with swarm_claim_task. When done, call "
            "swarm_complete_task with a brief summary. If you discover work "
            "outside your scope, use swarm_add_task so another delegate can handle it.\n\n"
            "Complete the task thoroughly and provide clear summaries "
            "of what you changed and why."
        )
        return [{"role": "user", "content": "\n\n---\n\n".join(parts)}]

    async def _create_delegate_stream(
        self, spec: DelegateSpec, messages: List[Dict[str, Any]], plan_id: str
    ):
        """Yield chunks from StreamingToolExecutor for this delegate."""
        from app.streaming_tool_executor import StreamingToolExecutor
        from app.agents.models import ModelManager
        from app.server import build_messages_for_streaming
        from app.context import get_project_root
        from app.context import set_project_root

        project_root = spec.project_root or get_project_root()
        # Set the ContextVar so all downstream calls (extract_codebase, etc.)
        # resolve files against the correct user project, not Ziya's own root.
        set_project_root(project_root)

        endpoint = ziya_env("ZIYA_ENDPOINT")
        if endpoint != "bedrock":
            yield {"type": "error", "content": f"Delegates not yet supported for endpoint: {endpoint}"}
            return

        state = ModelManager.get_state()
        # Per-delegate model override: a delegate can run on a cheaper/
        # faster model (or, for users who want it, a specific model) than
        # the top-level conversation. model_id_override wins outright;
        # otherwise model_name or model_tier (tier preferred — portable
        # across endpoints/time). Cross-endpoint delegate routing isn't
        # supported yet (delegates require bedrock, above), so
        # spec.model_endpoint is intentionally not applied here.
        _delegate_model_override = (
            spec.model_name or spec.model_tier
        ) if not spec.model_id_override else None
        # Off the event loop: the first executor for a model builds its
        # Bedrock client (boto3 session, STS identity call).
        executor = await asyncio.to_thread(
            StreamingToolExecutor,
            profile_name=state.get("aws_profile"),
            region=state.get("aws_region", "us-west-2"),
            model_id=spec.model_id_override,
            model_override=_delegate_model_override,
        )

        # Resolve skill prompt if delegate has an assigned skill.  Off the
        # event loop: constructing SkillStorage scans every skill root and
        # tokenizes every SKILL.md body.
        skill_prompt = ""
        if spec.skill_id:
            skill_prompt = await asyncio.to_thread(
                _resolve_delegate_skill_prompt,
                self.project_dir, spec.skill_id, project_root,
            )

        conv_id = spec.conversation_id or f"delegate_{spec.delegate_id}"
        # See app/server.py stream_chunks for rationale: this can run
        # synchronous, CPU-bound document extraction (pdfplumber, etc.) and
        # must not block the shared event loop that also services other
        # requests/delegates on this process.
        lc_messages = await asyncio.to_thread(
            build_messages_for_streaming,
            question=messages[0]["content"] if messages else "",
            chat_history=[],
            files=spec.files,
            conversation_id=conv_id,
            use_langchain_format=True,
            system_prompt_addition=skill_prompt,
        )

        # Create swarm coordination tools for this delegate
        from app.agents.swarm_tools import create_swarm_tools
        swarm_tools = create_swarm_tools(
            plan_id=plan_id,
            delegate_id=spec.delegate_id,
            get_manager=lambda: self,
        )

        # Priority hold (app/utils/priority_hold.py): a delegate is the work
        # of the conversation that launched its plan, and is not held while
        # that conversation has priority.
        _plan = self._plans.get(plan_id)
        if _plan is not None and conv_id:
            from app.utils import priority_hold
            priority_hold.note_parent(conv_id, getattr(_plan, "source_conversation_id", None))

        async for chunk in executor.stream_with_tools(
            lc_messages, conversation_id=conv_id, project_root=project_root,
            is_delegate=True, extra_tools=swarm_tools,
        ):
            yield chunk

    # ------------------------------------------------------------------
    # Storage helpers (lazy imports to avoid circular deps)
    # ------------------------------------------------------------------

    def _get_chat_storage(self):
        from app.storage.chats import ChatStorage
        return ChatStorage(self.project_dir)

    def _get_group_storage(self):
        from app.storage.groups import ChatGroupStorage
        return ChatGroupStorage(self.project_dir)

    def _get_context_storage(self, project_root: Optional[str] = None):
        from app.storage.contexts import ContextStorage
        from app.services.token_service import TokenService
        storage = ContextStorage(self.project_dir, TokenService())
        pp = project_root or ziya_env("ZIYA_USER_CODEBASE_DIR") or ""
        if pp:
            storage.set_project_path(pp)
        return storage

    def _patch_group_task_plan(
        self, group_id: str, task_plan: TaskPlan
    ) -> None:
        """Write task_plan directly onto a ChatGroup's JSON."""
        with self._persist_lock:
            gs = self._get_group_storage()
            gf = gs._read_groups_file()
            for i, g in enumerate(gf.groups):
                if g.id == group_id:
                    d = g.model_dump()
                    d["taskPlan"] = task_plan.model_dump()
                    d["systemInstructions"] = task_plan.description
                    d["updatedAt"] = int(time.time() * 1000)
                    gf.groups[i] = ChatGroup(**d)
                    break
            gs._write_groups_file(gf)

    def _patch_chat_delegate_meta(
        self, chat_id: str, meta: DelegateMeta
    ) -> None:
        with self._persist_lock:
            cs = self._get_chat_storage()
            chat = cs.get(chat_id)
            if not chat:
                return
            d = chat.model_dump()
            d["delegateMeta"] = meta.model_dump()
            d["lastActiveAt"] = int(time.time() * 1000)
            d["_version"] = int(time.time() * 1000)
            cs._write_json(cs._chat_file(chat_id), d)

    def _patch_chat_crystal(
        self, chat_id: str, crystal: MemoryCrystal
    ) -> None:
        with self._persist_lock:
            cs = self._get_chat_storage()
            chat = cs.get(chat_id)
            if not chat:
                return
            d = chat.model_dump()
            dm = d.get("delegateMeta", {})
            dm["crystal"] = crystal.model_dump()
            dm["status"] = "crystal"
            d["delegateMeta"] = dm
            d["lastActiveAt"] = int(time.time() * 1000)
            d["_version"] = int(time.time() * 1000)
            cs._write_json(cs._chat_file(chat_id), d)

    def _patch_chat_status(self, chat_id: str, status: str) -> None:
        with self._persist_lock:
            cs = self._get_chat_storage()
            chat = cs.get(chat_id)
            if not chat:
                return
            d = chat.model_dump()
            dm = d.get("delegateMeta", {})
            dm["status"] = status
            d["delegateMeta"] = dm
            d["lastActiveAt"] = int(time.time() * 1000)
            d["_version"] = int(time.time() * 1000)
            cs._write_json(cs._chat_file(chat_id), d)

    # ------------------------------------------------------------------
    # Active Orchestrator
    # ------------------------------------------------------------------

    async def _orchestrator_receive_crystal(
        self, plan_id: str, delegate_id: str, crystal: MemoryCrystal,
    ) -> None:
        """Process a crystal arrival in the orchestrator conversation.

        Posts the crystal as a labeled message, then runs an orchestrator
        LLM turn to analyze and optionally direct follow-up work.
        """
        plan = self._plans.get(plan_id)
        if not plan or not plan.orchestrator_id:
            return

        spec = self._find_spec(plan, delegate_id)
        spec_name = spec.name if spec else delegate_id
        spec_emoji = spec.emoji if spec else "🔵"

        # 1. Post crystal arrival as incoming message
        files_md = ""
        if crystal.files_changed:
            files_md = "\n".join(
                f"  - `{fc.path}` {fc.line_delta}" for fc in crystal.files_changed[:5]
            )
            files_md = f"\nFiles changed:\n{files_md}"

        decisions_md = ""
        if crystal.decisions:
            decisions_md = "\nKey decisions: " + "; ".join(crystal.decisions[:3])

        incoming = (
            f"**{spec_emoji} {spec_name} → orchestrator:** [Crystal received]\n\n"
            f"{self._clean_crystal_summary(crystal.summary, max_length=800)}"
            f"{files_md}"
            f"{decisions_md}\n\n"
            f"*({crystal.original_tokens:,} → {crystal.crystal_tokens:,} tokens)*"
        )
        self._persist_delegate_message(plan.orchestrator_id, "assistant", incoming)
        await delegate_stream_relay.push(plan.orchestrator_id, {
            "type": "orchestrator_message",
            "content": incoming,
        })

        # 2. Run orchestrator LLM turn to analyze
        completed = [
            did for did, st in self._statuses.get(plan_id, {}).items()
            if st == "crystal"
        ]
        total = len(plan.delegate_specs)
        progress = f"{len(completed)}/{total}"

        analysis_prompt = (
            f"You are the orchestrator for task plan '{plan.name}'.\n\n"
            f"Progress: {progress} delegates completed.\n\n"
            f"Delegate '{spec_name}' just completed with this crystal:\n"
            f"Summary: {crystal.summary}\n"
            f"Files: {', '.join(fc.path for fc in crystal.files_changed[:5])}\n"
            f"Decisions: {'; '.join(crystal.decisions[:3])}\n\n"
            f"Briefly analyze: Is this acceptable? Any concerns? "
            f"Note any cross-delegate dependencies or conflicts. "
            f"Respond in 2-4 sentences."
        )

        try:
            analysis = await self._orchestrator_llm_call(analysis_prompt)
            if analysis:
                response = (
                    f"**orchestrator → {spec_emoji} {spec_name}:** {analysis}"
                )
                self._persist_delegate_message(
                    plan.orchestrator_id, "assistant", response
                )
                await delegate_stream_relay.push(plan.orchestrator_id, {
                    "type": "orchestrator_message",
                    "content": response,
                })
        except (OSError, RuntimeError, asyncio.TimeoutError, ValueError) as exc:
            logger.warning(f"🎯 Orchestrator analysis failed: {exc}")

    async def _orchestrator_final_synthesis(self, plan_id: str) -> str:
        """Run the orchestrator's final synthesis when all delegates complete."""
        plan = self._plans.get(plan_id)
        if not plan or not plan.orchestrator_id:
            return ""

        crystals = self._crystals.get(plan_id, {})
        statuses = self._statuses.get(plan_id, {})

        # Detect research-heavy plans: most delegates wrote .ziya artifacts
        # rather than source code. These need richer synthesis since the
        # findings themselves are the deliverable.
        research_crystal_count = sum(
            1 for c in crystals.values()
            if c and any('.ziya/tasks/' in fc.path for fc in c.files_changed)
        )
        is_research_plan = research_crystal_count > len(crystals) / 2

        crystal_summaries = []
        for spec in plan.delegate_specs:
            c = crystals.get(spec.delegate_id)
            status = statuses.get(spec.delegate_id, "unknown")
            if c:
                crystal_summaries.append(
                    f"- {spec.emoji} {spec.name} ({status}): {c.summary}"
                )
            else:
                crystal_summaries.append(
                    f"- {spec.emoji} {spec.name} ({status}): No crystal"
                )

        if is_research_plan:
            synthesis_prompt = (
                f"You are the orchestrator for task plan '{plan.name}'.\n"
                f"Description: {plan.description}\n\n"
                f"All {len(plan.delegate_specs)} delegates have completed. "
                f"Here are their results:\n\n"
                + "\n".join(crystal_summaries) + "\n\n"
                f"Present the COMPLETE deliverable inline. The user is waiting "
                f"for the full findings — do NOT summarize, do NOT say 'see file X'. "
                f"Structure the output with clear headings and numbered items. "
                f"Include all specific file paths, line numbers, severity ratings, "
                f"and fix descriptions from the delegate findings. "
                f"This response IS the final product the user will read.\n\n"
                f"Do NOT reference .ziya/ paths, internal artifacts, or delegate "
                f"scratch files. Those are internal — only reference actual source paths."
            )
        else:
            synthesis_prompt = (
                f"You are the orchestrator for task plan '{plan.name}'.\n"
                f"Description: {plan.description}\n\n"
                f"All {len(plan.delegate_specs)} delegates have completed. "
                f"Here are their results:\n\n"
                + "\n".join(crystal_summaries) + "\n\n"
                f"Provide a final synthesis: What was accomplished overall? "
                f"Any gaps or concerns? What should the user know? "
                f"Respond in a structured summary (5-10 sentences)."
            )

        try:
            synthesis = await self._orchestrator_llm_call(synthesis_prompt)
            if synthesis:
                msg = f"**orchestrator → source:** ✅ Final Synthesis\n\n{synthesis}"
                self._persist_delegate_message(
                    plan.orchestrator_id, "assistant", msg
                )
                await delegate_stream_relay.push(plan.orchestrator_id, {
                    "type": "orchestrator_message",
                    "content": msg,
                })
                return synthesis
        except (OSError, RuntimeError, asyncio.TimeoutError, ValueError) as exc:
            logger.warning(f"🎯 Orchestrator synthesis failed: {exc}")
        return ""

    async def _orchestrator_llm_call(self, prompt: str) -> str:
        """Make a lightweight LLM call for orchestrator analysis."""
        from app.agents.agent import model as lazy_model
        from langchain_core.messages import HumanMessage
        from app.utils.execution_path_stats import record
        record("wrapper_orchestrator_call")

        wrapper = lazy_model.get_model()
        if wrapper is None:
            raise RuntimeError("No model available for orchestrator call")

        raw_model = getattr(wrapper, 'model', wrapper)
        # Only unwrap a second time if the inner object is a known LangChain
        # model wrapper (has 'ainvoke'), not an arbitrary auto-attribute.
        if raw_model is not wrapper:
            inner = getattr(raw_model, 'model', None)
            if inner is not None and hasattr(inner, 'ainvoke'):
                raw_model = inner

        response = await raw_model.ainvoke([HumanMessage(content=prompt)])
        text = response.content if hasattr(response, "content") else str(response)
        return text.strip()[:20000]

    # ------------------------------------------------------------------
    # Incremental message persistence
    # ------------------------------------------------------------------

    def _update_delegate_assistant_message(
        self, chat_id: Optional[str], content: str, *, msg_id: Optional[str] = None
    ) -> Optional[str]:
        """Create or update a specific assistant message for incremental streaming.

        Returns the message ID so callers can track the same message across flushes.
        """
        if not chat_id or not content.strip():
            return msg_id
        from app.models.chat import Message
        import uuid as _uuid
        with self._persist_lock:
            cs = self._get_chat_storage()
            chat = cs.get(chat_id)
            if not chat:
                return msg_id

            # Find the specific message we're updating by ID, or create a new one
            target_idx = None
            if msg_id:
                for i, m in enumerate(chat.messages):
                    if m.id == msg_id:
                        target_idx = i
                        break

            if target_idx is not None:
                existing = chat.messages[target_idx]
                chat.messages[target_idx] = Message(
                    id=existing.id, role="assistant",
                    content=content, timestamp=int(time.time() * 1000),
                )
                used_id = existing.id
            else:
                new_id = str(_uuid.uuid4())
                chat.messages.append(Message(
                    id=new_id, role="assistant",
                    content=content, timestamp=int(time.time() * 1000),
                ))
                used_id = new_id
            chat.lastActiveAt = int(time.time() * 1000)
            cs._write_json(cs._chat_file(chat_id), chat.model_dump())
            return used_id

    def _post_completion_to_source(self, plan_id: str, synthesis: str = "") -> None:
        """Write a summary message to the conversation that launched this plan."""
        plan = self._plans.get(plan_id)
        if not plan or not plan.source_conversation_id:
            return

        crystals = self._crystals.get(plan_id, {})
        statuses = self._statuses.get(plan_id, {})

        # Build per-delegate rows
        rows: list[str] = []
        for spec in plan.delegate_specs:
            did = spec.delegate_id
            status = statuses.get(did, "unknown")
            icon = "✅" if status == "crystal" else "❌"
            crystal = crystals.get(did)
            files_col = ""
            if crystal and crystal.files_changed:
                files_col = ", ".join(
                    f"`{fc.path}` {fc.line_delta}" for fc in crystal.files_changed[:3]
                )
            rows.append(f"| {spec.emoji} {spec.name} | {icon} {status} | {files_col} |")

        table = "\n".join(rows)

        crystal_count = len(crystals)
        total = len(plan.delegate_specs)
        failed_count = sum(1 for s in statuses.values() if s == "failed")

        # Collect key decisions across all crystals
        all_decisions: list[str] = []
        for c in crystals.values():
            all_decisions.extend(c.decisions[:2])
        decisions_md = ""
        if all_decisions:
            items = "\n".join(f"- {d}" for d in all_decisions[:6])
            decisions_md = f"\n\n**Key decisions across delegates:**\n{items}"

        # Clean crystal summaries (prose only, no tool noise)
        summaries: list[str] = []
        for spec in plan.delegate_specs:
            c = crystals.get(spec.delegate_id)
            if c and c.summary:
                # Research delegates get more space since findings ARE content
                has_research_artifacts = any('.ziya/tasks/' in fc.path for fc in c.files_changed)
                limit = 1500 if has_research_artifacts else 500
                clean = self._clean_crystal_summary(c.summary, max_length=limit)
                summaries.append(f"**{spec.name}:** {clean}")
        summaries_md = ""
        if summaries:
            body = "\n\n".join(summaries)
            summaries_md = f"\n\n<details>\n<summary>Delegate results ({len(summaries)} delegates)</summary>\n\n{body}\n\n</details>"

        # Full artifacts per delegate — expandable for deep inspection
        artifacts_md = ""
        artifact_blocks: list[str] = []
        for spec in plan.delegate_specs:
            c = crystals.get(spec.delegate_id)
            if c and c.summary and len(c.summary) > 200:
                artifact_blocks.append(
                    f"<details>\n"
                    f"<summary>{spec.emoji} {spec.name} — full output</summary>\n\n"
                    f"{c.summary}\n"
                    f"</details>"
                )
        if artifact_blocks:
            artifacts_md = (
                f"\n\n---\n\n**Full delegate outputs** (click to expand):\n\n"
                + "\n\n".join(artifact_blocks)
            )

        if failed_count:
            header = f"## ⚠️ Task Plan Partial: {plan.name}"
            count_line = f"**{crystal_count}/{total}** delegates completed successfully, **{failed_count}** failed."
        else:
            header = f"## ✅ Task Plan Complete: {plan.name}"
            count_line = f"**{crystal_count}/{total}** delegates completed successfully."

        # Build with synthesis FIRST if available — that's what the user wants
        content = f"{header}\n\n{count_line}\n\n"

        if synthesis:
            content += f"{synthesis}\n\n---\n\n"

        # Collapse metadata — users rarely need it
        content += (
            f"<details>\n"
            f"<summary>Delegate details ({crystal_count} completed)</summary>\n\n"
            f"| Delegate | Status | Files Changed |\n"
            f"|----------|--------|---------------|\n"
            f"{table}"
            f"{decisions_md}"
            f"{summaries_md}\n\n"
            f"</details>"
            )
        content += artifacts_md

        from app.models.chat import Message
        import uuid as _uuid
        msg = Message(
            id=str(_uuid.uuid4()),
            role="assistant",
            content=content,
            timestamp=int(time.time() * 1000),
        )
        cs = self._get_chat_storage()
        cs.add_message(plan.source_conversation_id, msg)
        logger.info(
            f"📬 Posted completion summary to source conversation "
            f"{plan.source_conversation_id[:8]}"
        )

    def _post_progress_to_source(
        self, plan_id: str, delegate_id: str, crystal: MemoryCrystal,
    ) -> None:
        """Post a progress update to the source conversation per crystal, embedding report content inline."""
        plan = self._plans.get(plan_id)
        if not plan or not plan.source_conversation_id:
            return

        spec = self._find_spec(plan, delegate_id)
        name = f"{spec.emoji} {spec.name}" if spec else delegate_id
        total = len(plan.delegate_specs)
        done = sum(
            1 for s in self._statuses.get(plan_id, {}).values()
            if s == "crystal"
        )

        # Build a one-line header preview from structured data.
        header_parts = []
        if crystal.decisions:
            header_parts.append(crystal.decisions[0][:80])
        if crystal.files_changed:
            source_files = [f for f in crystal.files_changed if '.ziya/tasks/' not in f.path]
            artifact_files = [f for f in crystal.files_changed if '.ziya/tasks/' in f.path]
            if source_files:
                header_parts.append(f"{len(source_files)} file(s) changed")
        summary_preview = " · ".join(header_parts) if header_parts else \
            self._clean_crystal_summary(crystal.summary, max_length=120)

        content = f"💎 **{done}/{total}** — {name} completed: {summary_preview}"

        # Embed artifact report files as collapsed sections so the user can
        # read the findings directly without navigating elsewhere.
        artifact_files = [
            f for f in crystal.files_changed if '.ziya/tasks/' in f.path
        ] if crystal.files_changed else []
        if artifact_files:
            from app.context import get_project_root
            project_root = (spec.project_root if spec else None) or get_project_root()
            report_blocks: list[str] = []
            for fc in artifact_files:
                abs_path = os.path.join(project_root, fc.path) if project_root else fc.path
                try:
                    with open(abs_path, "r", encoding="utf-8") as fh:
                        file_content = fh.read().strip()
                except OSError:
                    file_content = f"_(could not read {fc.path})_"
                report_title = os.path.basename(fc.path).replace("-", " ").replace("_", " ")
                if report_title.lower().endswith(".md"):
                    report_title = report_title[:-3]
                report_blocks.append(
                    f"<details>\n"
                    f"<summary>📄 {report_title}</summary>\n\n"
                    f"{file_content}\n\n"
                    f"</details>"
                )
            if report_blocks:
                content += "\n\n" + "\n\n".join(report_blocks)

        from app.models.chat import Message
        import uuid as _uuid
        msg = Message(
            id=str(_uuid.uuid4()),
            role="assistant",
            content=content,
            timestamp=int(time.time() * 1000),
        )
        cs = self._get_chat_storage()
        cs.add_message(plan.source_conversation_id, msg)

    def _persist_delegate_message(
        self, chat_id: str, role: str, content: str
    ) -> None:
        """Write a message (human or assistant) to a delegate's chat file."""
        from app.models.chat import Message
        cs = self._get_chat_storage()
        msg = Message(
            id=str(uuid.uuid4()),
            role=role,
            content=content,
            timestamp=int(time.time() * 1000),
        )
        cs.add_message(chat_id, msg)

    def _persist_plan(self, plan_id: str) -> None:
        plan = self._plans.get(plan_id)
        if not plan:
            return

        # Reverse-lookup the group_id for this plan
        group_id = None
        for gid, pid in self._group_to_plan.items():
            if pid == plan_id:
                group_id = gid
                break
        if not group_id:
            logger.warning(f"_persist_plan: no group_id found for plan {plan_id[:8]}")
            return

        with self._persist_lock:
            gs = self._get_group_storage()
            gf = gs._read_groups_file()
            for i, g in enumerate(gf.groups):
                if g.id == group_id:
                    d = g.model_dump()
                    d["taskPlan"] = plan.model_dump(mode="json")
                    gf.groups[i] = ChatGroup(**d)
                    gs._write_groups_file(gf)
                    return

    # ------------------------------------------------------------------
    # Utilities
    # ------------------------------------------------------------------

    async def _on_subplan_complete(self, sub_plan_id: str) -> None:
        """Roll sub-plan results up to the parent plan."""
        sub_plan = self._plans.get(sub_plan_id)
        if not sub_plan or not sub_plan.parent_plan_id:
            return  # Not a sub-plan

        parent_plan_id = sub_plan.parent_plan_id
        parent_delegate_id = sub_plan.parent_delegate_id
        parent_plan = self._plans.get(parent_plan_id)
        if not parent_plan:
            logger.warning(
                f"Sub-plan {sub_plan.name} completed but parent plan "
                f"{parent_plan_id[:8]} not found"
            )
            return

        # Clear this sub-plan from the parent's pending set so
        # _is_plan_complete can proceed when all are done.
        pending = getattr(parent_plan, 'pending_subplan_ids', set())
        pending.discard(sub_plan_id)
        parent_plan.pending_subplan_ids = pending
        self._persist_plan(parent_plan_id)

        # Build a rolled-up summary of all sub-plan crystals
        sub_crystals = self._crystals.get(sub_plan_id, {})
        crystal_summaries = []
        all_files: List[str] = []
        for did, crystal in sub_crystals.items():
            crystal_summaries.append(f"- **{did}:** {self._clean_crystal_summary(crystal.summary, max_length=300)}")
            all_files.extend(fc.path for fc in crystal.files_changed)

        summary_text = (
            f"Sub-plan '{sub_plan.name}' completed "
            f"({len(sub_crystals)}/{len(sub_plan.delegate_specs)} delegates). "
        )
        if crystal_summaries:
            summary_text += "\n" + "\n".join(crystal_summaries)

        # Add a task entry on the parent plan's task list
        from app.models.delegate import SwarmTask
        with self._persist_lock:
            parent_plan.task_list.append(SwarmTask(
                task_id=f"st_subplan_{sub_plan_id[:8]}",
                title=f"Sub-plan: {sub_plan.name}",
                status="done",
                added_by=parent_delegate_id or "",
                summary=f"{len(sub_crystals)}/{len(sub_plan.delegate_specs)} delegates completed",
                created_at=sub_plan.created_at,
                completed_at=sub_plan.completed_at or time.time(),
                tags=["subplan"],
            ))
            self._persist_plan(parent_plan_id)

        # Notify parent plan's orchestrator
        if parent_plan.orchestrator_id:
            label = (
                f"**sub-plan → orchestrator:** ✅ Sub-plan **{sub_plan.name}** "
                f"completed ({len(sub_crystals)}/{len(sub_plan.delegate_specs)} crystals)\n\n"
                f"{summary_text}"
            )
            self._persist_delegate_message(
                parent_plan.orchestrator_id, "assistant", label,
            )

        # Post results to spawning delegate's conversation
        if parent_delegate_id:
            for spec in parent_plan.delegate_specs:
                if spec.delegate_id == parent_delegate_id and spec.conversation_id:
                    msg = (
                        f"**sub-plan complete:** {sub_plan.name}\n\n"
                        f"{summary_text}"
                    )
                    self._persist_delegate_message(
                        spec.conversation_id, "assistant", msg,
                    )
                    break

        logger.info(
            f"📤 Sub-plan '{sub_plan.name}' rolled up to parent plan "
            f"'{parent_plan.name}' ({parent_plan_id[:8]})"
        )

        # Re-check parent plan completion now that sub-plan is done
        if parent_plan.status not in ("completed", "completed_partial", "cancelled"):
            if self._is_plan_complete(parent_plan_id):
                statuses = self._statuses.get(parent_plan_id, {})
                has_failures = any(s == "failed" for s in statuses.values())
                parent_plan.status = "completed_partial" if has_failures else "completed"
                parent_plan.completed_at = time.time()
                self._persist_plan(parent_plan_id)
                synthesis = await self._orchestrator_final_synthesis(parent_plan_id)
                self._post_completion_to_source(parent_plan_id, synthesis)
                if parent_plan.orchestrator_id:
                    await delegate_stream_relay.push(
                        parent_plan.orchestrator_id, {"type": "stream_end"}
                    )
                logger.info(f"✅ Parent plan finalized after sub-plan: {parent_plan.name}")
                await self._on_subplan_complete(parent_plan_id)

    def _persist_checkpoint(
        self, plan_id: str, delegate_id: str, accumulated: str, checkpoints: list
    ) -> None:
        """Write an interim checkpoint for crash recovery."""
        key = f"{plan_id}:{delegate_id}"
        self._checkpoints[key] = {
            "accumulated": accumulated,
            "checkpoints": checkpoints,
            "ts": time.time(),
        }
        logger.debug(
            f"📌 Checkpoint #{len(checkpoints)} for {delegate_id[:8]}: "
            f"{len(accumulated)} chars"
        )

    def _get_checkpoint(self, plan_id: str, delegate_id: str) -> Optional[dict]:
        """Retrieve the latest checkpoint for a delegate, if any."""
        return self._checkpoints.get(f"{plan_id}:{delegate_id}")

    def _has_active_subplans(self, plan_id: str, delegate_id: str) -> bool:
        """Check if a delegate has spawned sub-plans that are still running."""
        for pid, plan in self._plans.items():
            if (plan.parent_plan_id == plan_id
                    and plan.parent_delegate_id == delegate_id
                    and plan.status not in ("completed", "completed_partial",
                                            "cancelled", "failed")):
                return True
        return False

    async def _attempt_rescue(
        self, plan_id: str, spec: DelegateSpec,
        accumulated: str, checkpoints: list,
    ) -> bool:
        """Try to rescue a failed delegate by spawning a continuation.

        Returns True if rescue was launched, False if not worth attempting.
        """
        did = spec.delegate_id
        plan = self._plans.get(plan_id)
        if not plan:
            return False

        # Don't rescue if the delegate has active sub-plans — they may
        # still complete and the failure might just be the parent's
        # stream wrapper, not the actual work.
        if self._has_active_subplans(plan_id, did):
            logger.info(
                f"🛡️ Skipping rescue for {spec.name} — has active sub-plans"
            )
            return False

        # Only rescue if there's meaningful partial work to continue from
        checkpoint = self._get_checkpoint(plan_id, did)
        prior_work = ""
        if checkpoint and checkpoint["accumulated"]:
            prior_work = checkpoint["accumulated"]
        elif accumulated:
            prior_work = accumulated

        if len(prior_work) < 200:
            logger.info(f"🛡️ Skipping rescue for {spec.name} — insufficient prior work")
            return False

        # Don't retry more than once
        retry_key = f"{plan_id}:{did}:rescued"
        if self._checkpoints.get(retry_key):
            logger.info(f"🛡️ Skipping rescue for {spec.name} — already rescued once")
            return False
        self._checkpoints[retry_key] = True

        logger.info(f"🚑 Attempting rescue for {spec.name} ({len(prior_work)} chars of prior work)")

        # Build a continuation spec reusing the same conversation
        rescue_scope = (
            f"CONTINUATION — the previous attempt crashed after producing "
            f"{len(prior_work)} characters of work. Here is what was "
            f"accomplished so far:\n\n"
            f"---\n{prior_work[-3000:]}\n---\n\n"
            f"Continue from where this left off. Do NOT repeat work already "
            f"done. Complete the remaining tasks from the original scope:\n\n"
            f"{spec.scope}"
        )
        rescue_spec = DelegateSpec(
            delegate_id=did,
            name=f"{spec.name} (rescue)",
            scope=rescue_scope,
            files=spec.files,
            dependencies=spec.dependencies,
            emoji=spec.emoji,
            conversation_id=spec.conversation_id,
        )

        # Reset delegate status so the pipeline re-runs it
        statuses = self._statuses.get(plan_id, {})
        statuses[did] = "running"
        self._persist_plan(plan_id)

        # Launch directly — don't go through the full plan dispatch
        asyncio.create_task(
            self._run_delegate(plan_id, rescue_spec),
            name=f"rescue-{did[:8]}",
        )
        return True

    async def _spawn_and_start_dynamic_delegate(
        self, plan_id: str, spec: DelegateSpec,
    ) -> None:
        """Create conversation infrastructure for a dynamically-requested
        delegate and start it when its dependencies are met."""
        plan = self._plans.get(plan_id)
        if not plan:
            return

        try:
            chat_storage = self._get_chat_storage()

            group_id = None
            for gid, pid in self._group_to_plan.items():
                if pid == plan_id:
                    group_id = gid
                    break
            if not group_id:
                logger.warning(
                    f"Cannot spawn dynamic delegate: no group for plan {plan_id[:8]}"
                )
                return

            # Create scoped Context for the delegate's files
            ctx_id = None
            if spec.files:
                # Reuse existing delegate context with same name to avoid duplicates
                ctx_storage = self._get_context_storage(spec.project_root)
                ctx_name = f"[D] {spec.name}"
                existing = next(
                    (c for c in ctx_storage.list() if c.name == ctx_name),
                    None,
                )
                ctx = existing or ctx_storage.create(ContextCreate(
                    name=ctx_name,
                    files=spec.files,
                ))
                ctx_id = ctx.id

            # Create delegate Chat in the plan's folder
            d_chat = chat_storage.create(ChatCreate(
                groupId=group_id,
                title=f"{spec.emoji} {spec.name}",
                contextIds=[ctx_id] if ctx_id else [],
            ))
            spec.conversation_id = d_chat.id

            self._patch_chat_delegate_meta(d_chat.id, DelegateMeta(
                role="delegate",
                plan_id=plan_id,
                delegate_id=spec.delegate_id,
                delegate_spec=spec,
                status="proposed",
                context_id=ctx_id,
            ))

            self._persist_plan(plan_id)
            await self._resolve_and_start(plan_id)
            logger.info(f"🆕 Dynamic delegate spawned: {spec.name} ({spec.delegate_id})")
        except (OSError, RuntimeError, asyncio.TimeoutError, ValueError, KeyError) as exc:
            logger.error(f"Failed to spawn dynamic delegate {spec.name}: {exc}", exc_info=True)

    @staticmethod
    def _clean_crystal_summary(text: str, max_length: int = 0) -> str:
        """Strip tool-call noise from a crystal summary for user display.

        Removes tool headers (🔧 **...**), fenced tool output blocks,
        sequential-thinking JSON fragments, and collapse runs of blank
        lines.  Returns clean prose suitable for the completion report.
        """
        import re
        if not text:
            return ""
        # Remove 🔧 tool header lines
        cleaned = re.sub(r'\n*🔧\s*\*\*[^*]*\*\*\n*', '\n', text)
        # Remove 🛠️ tool header lines
        cleaned = re.sub(r'\n*🛠️[^\n]*\n*', '\n', cleaned)
        # Remove fenced code blocks that look like tool output
        # (```...``` blocks shorter than 30 lines — keeps actual code diffs)
        def _strip_short_fences(m: re.Match) -> str:
            body = m.group(0)
            if body.count('\n') < 30:
                return '\n'
            return body
        cleaned = re.sub(r'```[^\n]*\n[\s\S]*?```', _strip_short_fences, cleaned)
        # Remove sequential-thinking JSON fragments
        cleaned = re.sub(r'\{[^}]*"thoughtNumber"[^}]*\}', '', cleaned)
        # Remove references to internal .ziya/tasks/ scratch paths — these are
        # meaningless UUIDs that the LLM will abbreviate or parrot unhelpfully.
        # Matches paths like ".ziya/tasks/caaf71ab-.../topic/file.md"
        cleaned = re.sub(r'\.ziya/tasks/[a-f0-9-]+/\S+', '[internal artifact]', cleaned)
        # Remove "▶ Expand (Output ...)" lines
        cleaned = re.sub(r'▶\s*Expand\s*\(Output[^\n]*\n?', '', cleaned)
        # Remove directory listing blocks (header + 2-space-indented entries)
        cleaned = re.sub(r'Contents of \S+\s*\[\d+ entries\][^\n]*\n(?:  \S[^\n]*\n)*', '', cleaned)
        # Collapse multiple blank lines
        cleaned = re.sub(r'\n{3,}', '\n\n', cleaned).strip()
        if max_length and len(cleaned) > max_length:
            cleaned = cleaned[:max_length] + '…'
        return cleaned

    @staticmethod
    def _find_spec(plan: TaskPlan, delegate_id: str) -> Optional[DelegateSpec]:
        for s in plan.delegate_specs:
            if s.delegate_id == delegate_id:
                return s
        return None

    def _is_plan_complete(self, plan_id: str) -> bool:
        plan = self._plans.get(plan_id)
        if not plan:
            return False

        # Don't complete while sub-plans are still running
        pending = getattr(plan, 'pending_subplan_ids', set())
        if pending:
            logger.debug(f"Plan {plan_id[:8]} has {len(pending)} pending sub-plan(s)")
            return False

        # 'interrupted' is NOT terminal — it means a delegate was mid-flight
        # when the server restarted and needs retry/promote to proceed.
        terminal = {"crystal", "failed"}
        return bool(self._statuses.get(plan_id)) and all(
            s in terminal for s in self._statuses.get(plan_id, {}).values()
        )

    async def _emit(
        self,
        plan_id: str,
        delegate_id: Optional[str],
        event: str,
        data: Dict[str, Any],
    ) -> None:
        cb = self._callbacks.get(plan_id)
        if cb:
            try:
                await cb(plan_id, delegate_id, event, data)
            except Exception as exc:  # Intentionally broad: user-supplied progress callback
                logger.warning(f"Progress callback error: {exc}")

    async def cancel_plan(self, plan_id: str) -> None:
        """Cancel all running delegates in a plan."""
        for did, task in self._tasks.get(plan_id, {}).items():
            if not task.done():
                task.cancel()
                logger.info(f"🛑 Cancelling delegate {did[:8]}")
        self._running.pop(plan_id, None)
        self._tasks.pop(plan_id, None)
        plan = self._plans.get(plan_id)
        if plan:
            plan.status = "cancelled"
            self._persist_plan(plan_id)
        await self._emit(plan_id, None, "plan_cancelled", {})

    def cleanup_plan(self, plan_id: str) -> None:
        """Remove in-memory state and scratch files for a completed/cancelled plan."""
        # Clean up disk scratch directory first (while we still know the plan_id)
        try:
            from app.agents.swarm_scratch import get_scratch_manager
            scratch = get_scratch_manager(str(self.project_dir.parent))
            scratch.cleanup_task(plan_id)
        except (ImportError, OSError, RuntimeError) as exc:
            logger.warning(f"🗑️ Scratch cleanup failed for plan {plan_id[:8]}: {exc}")

        for attr in (
            self._plans, self._statuses, self._crystals,
            self._running, self._tasks, self._callbacks,
        ):
            attr.pop(plan_id, None)
        # Also clear checkpoints for this plan
        stale_keys = [k for k in self._checkpoints if k.startswith(f"{plan_id}:")]
        for k in stale_keys:
            del self._checkpoints[k]
        self._plan_last_accessed.pop(plan_id, None)

    def evict_stale_plans(self, max_age_seconds: float = 7200) -> List[str]:
        """Evict plans not accessed for more than max_age_seconds.

        Only terminal plans (completed, cancelled, completed_partial) are
        eligible for eviction.  Running plans are never evicted regardless
        of age — their asyncio Tasks hold live references.

        Returns list of evicted plan_ids.
        """
        now = time.time()
        evicted: List[str] = []
        terminal = {"completed", "cancelled", "completed_partial"}

        for plan_id in list(self._plans):
            plan = self._plans.get(plan_id)
            if not plan:
                continue
            status = getattr(plan, "status", "unknown")
            if status not in terminal:
                continue
            last = self._plan_last_accessed.get(plan_id, 0)
            if (now - last) > max_age_seconds:
                self.cleanup_plan(plan_id)
                evicted.append(plan_id)

        if evicted:
            logger.info(f"♻️ DelegateManager: evicted {len(evicted)} stale plan(s)")
        return evicted

# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_instances: Dict[str, DelegateManager] = {}

_instance_last_used: Dict[str, float] = {}

# CWE-400: project_id is a client-supplied URL path parameter (app/api/
# delegates.py) with no validation that it corresponds to a real, existing
# project (get_project_dir() is a pure string join) — a client repeatedly
# hitting a delegate endpoint with distinct arbitrary project_id values grows
# this cache without bound, one DelegateManager (with its own asyncio state
# and locks) per distinct value. Bounded the same way FileStateManager
# bounds its per-conversation cache: a hard cap plus an idle TTL, evicting
# oldest-by-last-use first.
_MAX_DELEGATE_MANAGER_INSTANCES = 50
_DELEGATE_MANAGER_IDLE_TTL_SECONDS = 3600  # 1 hour


def _has_running_plan(mgr: DelegateManager) -> bool:
    """True if mgr has any plan whose status is 'running' — such a manager
    must never be evicted, its asyncio Tasks hold live references."""
    return any(getattr(p, "status", None) == "running" for p in mgr._plans.values())


def _evict_stale_delegate_managers() -> None:
    """Evict delegate-manager instances over the cap or past the idle TTL.

    Called on every get_delegate_manager() so the cache self-bounds without
    a background task.
    """
    now = time.time()
    for pid in list(_instances.keys()):
        mgr = _instances.get(pid)
        if mgr is not None and _has_running_plan(mgr):
            continue
        last = _instance_last_used.get(pid, 0)
        if (now - last) > _DELEGATE_MANAGER_IDLE_TTL_SECONDS:
            _instances.pop(pid, None)
            _instance_last_used.pop(pid, None)

    overflow = len(_instances) - _MAX_DELEGATE_MANAGER_INSTANCES
    if overflow > 0:
        evictable_ids = sorted(
            (pid for pid in _instances if not _has_running_plan(_instances[pid])),
            key=lambda pid: _instance_last_used.get(pid, 0),
        )
        for pid in evictable_ids[:overflow]:
            _instances.pop(pid, None)
            _instance_last_used.pop(pid, None)


def get_delegate_manager(
    project_id: str = "",
    project_dir: Optional[Path] = None,
    **kwargs,
) -> DelegateManager:
    """Get or create a DelegateManager for the given project."""
    if not project_id:
        raise ValueError("get_delegate_manager requires a project_id when no instances exist")
    _instance_last_used[project_id] = time.time()
    if project_id not in _instances:
        if not project_dir:
            from app.utils.paths import get_project_dir
            project_dir = get_project_dir(project_id)
        mgr = DelegateManager(project_id, project_dir, **kwargs)
        mgr.rehydrate()
        _instances[project_id] = mgr
    # Evict AFTER insertion so the just-added entry is included in the
    # overflow calculation -- evicting before insertion let the cache
    # settle one entry above the cap under continuous growth (eviction
    # always saw len == cap, i.e. "not yet over", right before the new
    # entry pushed it to cap + 1).
    _evict_stale_delegate_managers()
    return _instances[project_id]

def reset_delegate_manager() -> None:
    """Reset the singleton (for testing)."""
    _instances.clear()
    _instance_last_used.clear()
