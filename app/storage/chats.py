"""
Chat storage implementation.
"""
from pathlib import Path
from typing import Optional, List
import uuid
import time

from app.utils.logging_utils import logger

from .base import BaseStorage, contained_path
from ..models.chat import Chat, ChatCreate, ChatUpdate, ChatSummary, Message
from .beads import count_open_beads_for_conversation
from ..models.work_item import count_open_work_items

# Per-file mtime cache for ChatStorage.list_summaries().
# Keyed by absolute path string; value is
#   (st_mtime, st_size, ChatSummary|None, group_id|None).
# Self-heals on any write because _write_json renames a temp file
# (new inode, new mtime).  Process-local — ChatStorage is constructed
# per-request so an instance attribute would be useless.  Summaries are
# tiny (~hundreds of bytes) so the cache is unbounded.
_summary_cache: dict = {}

class ChatStorage(BaseStorage[Chat]):
    """Storage for chats within a project."""
    
    def __init__(self, project_dir: Path):
        self.chats_dir = project_dir / "chats"
        super().__init__(self.chats_dir)
        self._enforcer = None

    def _write_json(self, filepath: Path, data: dict, *, results_inherited: bool = False) -> None:
        # Snapshot copied handles once, at creation; later sync cannot widen a
        # fork into access to results produced subsequently by its parent.
        # results_inherited: the caller took that snapshot already, before the
        # chat-record lock it writes under (chat_spawn._inherit_retained).
        if (not results_inherited and filepath.parent == self.chats_dir and data.get("id")
                and filepath == self._chat_file(data["id"]) and not filepath.exists()):
            from app.utils.tool_result_store import inherit_chat
            try:
                inherit_chat(data)
            except Exception:
                data["_retainedResultsInheritance"] = {"status": "unavailable",
                    "message": "Inherited retained tool results could not be copied."}
        super()._write_json(filepath, data)

    @property
    def enforcer(self):
        """Lazy-load the retention enforcer to avoid import cycles."""
        if self._enforcer is None:
            from app.plugins.data_retention import get_retention_enforcer
            self._enforcer = get_retention_enforcer()
        return self._enforcer

    def _is_chat_expired(self, chat: Chat) -> bool:
        """Check whether a chat has exceeded the retention policy TTL."""
        last_active_epoch = chat.lastActiveAt / 1000.0
        return self.enforcer.is_expired(last_active_epoch, "conversation_data")
    
    def _chat_file(self, chat_id: str) -> Path:
        return contained_path(self.chats_dir, f"{chat_id}.json")
    
    @staticmethod
    def strip_empty_assistant_messages(messages):
        """Drop assistant turns that carry no usable content.

        A Bedrock empty-200 completion (seen on opus4.8) gets persisted as a
        blank assistant turn.  Replaying such a turn produces another empty
        completion — a self-perpetuating loop.  We only ever drop *assistant*
        turns with empty/whitespace-only string content and no images; user,
        human, and system turns are never touched, and any assistant turn with
        real text or images is preserved.
        """
        cleaned = []
        for m in messages:
            role = (m.get("role") if isinstance(m, dict) else getattr(m, "role", "")) or ""
            content = (m.get("content") if isinstance(m, dict) else getattr(m, "content", "")) or ""
            images = (m.get("images") if isinstance(m, dict) else getattr(m, "images", None))
            if role == "assistant" and not (isinstance(content, str) and content.strip()) and not images:
                continue
            cleaned.append(m)
        return cleaned

    def get(self, chat_id: str) -> Optional[Chat]:
        data = self._read_json(self._chat_file(chat_id))
        if not data:
            return None
        chat = Chat(**data)
        if self._is_chat_expired(chat):
            logger.info(f"Chat {chat_id} expired per retention policy, removing")
            self.delete(chat_id)
            return None
        return chat
    
    def list(self, group_id: Optional[str] = None) -> List[Chat]:
        """List chats, optionally filtered by group."""
        chats = []
        if not self.chats_dir.exists():
            return chats
        
        for chat_file in self.chats_dir.glob("*.json"):
            # Skip _groups.json
            if chat_file.name.startswith('_'):
                continue
            if chat_file.name.endswith('.bindings.json'):
                continue
            
            data = self._read_json(chat_file)
            if data:
                chat = Chat(**data)
                if self._is_chat_expired(chat):
                    logger.info(f"Chat {chat.id} expired per retention policy, removing")
                    self.delete(chat.id)
                    continue
                # Filter by group if specified
                if group_id is not None:
                    if group_id == "ungrouped" and chat.groupId is None:
                        chats.append(chat)
                    elif chat.groupId == group_id:
                        chats.append(chat)
                else:
                    chats.append(chat)
        
        return sorted(chats, key=lambda c: c.lastActiveAt, reverse=True)

    def purge_expired(self) -> int:
        """
        Remove all chats that have exceeded the retention policy.

        Returns the number of chats purged.
        """
        purged = 0
        if not self.chats_dir.exists():
            return purged
        for chat_file in self.chats_dir.glob("*.json"):
            if chat_file.name.startswith('_'):
                continue
            if chat_file.name.endswith('.bindings.json'):
                continue
            data = self._read_json(chat_file)
            if data:
                try:
                    chat = Chat(**data)
                except Exception as e:
                    # One record that fails validation must not end the sweep
                    # for every other conversation in the project.
                    logger.warning("Expiry sweep skipped unparseable chat %s: %s", chat_file.name, e)
                    continue
                if self._is_chat_expired(chat):
                    logger.info(f"Purging expired chat {chat.id}")
                    self.delete(chat.id)
                    purged += 1
        return purged
    
    def list_summaries(self, group_id: Optional[str] = None) -> List[ChatSummary]:
        """List chats without messages for performance.

        Reads each chat file as a raw dict and pulls only the summary fields,
        skipping Pydantic validation of the full ``messages`` array.  On a
        project with several hundred chats the old path (``self.list()`` →
        ``Chat(**data)`` for every file) was the dominant backend cost on
        ``GET /api/v1/projects/{pid}/chats`` (~3 s for 850 chats).  Skipping
        message validation drops it by an order of magnitude because the
        ``Chat`` model validates every entry in ``messages: List[Message]``.
        """
        t0 = time.perf_counter()
        summaries = []
        if not self.chats_dir.exists():
            return summaries
        n_files = 0
        t_read_total = 0.0
        t_retention_total = 0.0
        t_stat_total = 0.0
        n_hit = 0
        n_miss = 0
        # (group_id, summary) pairs collected in-loop.  Group filter and
        # sort applied once at the end so the hot path stays branch-free
        # for the common case (no group_id).
        built: List[tuple] = []
        files = list(self.chats_dir.glob("*.json"))
        t_glob = time.perf_counter() - t0
        for chat_file in files:
            if chat_file.name.startswith('_'):
                continue
            if chat_file.name.endswith('.bindings.json'):
                continue
            n_files += 1

            try:
                t_s = time.perf_counter()
                st = chat_file.stat()
                t_stat_total += time.perf_counter() - t_s
            except OSError:
                continue

            path_str = str(chat_file)
            cached = _summary_cache.get(path_str)
            if cached is not None and cached[0] == st.st_mtime and cached[1] == st.st_size:
                n_hit += 1
                cached_summary = cached[2]
                cached_group_id = cached[3]
                if cached_summary is None:
                    continue
                # Retention is wall-clock-driven; re-check from cached lastActiveAt
                # so an entry cached as "live" earlier gets evicted if expired now.
                t_e = time.perf_counter()
                try:
                    if self.enforcer.is_expired(cached_summary.lastActiveAt / 1000.0, "conversation_data"):
                        logger.info(f"Chat {cached_summary.id} expired per retention policy, removing")
                        self.delete(cached_summary.id)
                        _summary_cache.pop(path_str, None)
                        t_retention_total += time.perf_counter() - t_e
                        continue
                except Exception as e:
                    logger.debug("Retention check failed for cached entry: %s", e)
                t_retention_total += time.perf_counter() - t_e
                built.append((cached_group_id, cached_summary))
                continue
            n_miss += 1

            t_r = time.perf_counter()
            data = self._read_json(chat_file)
            t_read_total += time.perf_counter() - t_r
            if not data:
                _summary_cache[path_str] = (st.st_mtime, st.st_size, None, None)
                continue

            # Expiry check — uses lastActiveAt only, no message validation.
            last_active = data.get('lastActiveAt') or 0
            t_e = time.perf_counter()
            try:
                if self.enforcer.is_expired(last_active / 1000.0, "conversation_data"):
                    chat_id = data.get('id')
                    if chat_id:
                        logger.info(f"Chat {chat_id} expired per retention policy, removing")
                        self.delete(chat_id)
                    # Don't cache — file is being deleted; next glob won't see it.
                    t_retention_total += time.perf_counter() - t_e
                    continue
            except Exception as e:
                # Retention failure is non-fatal; keep the chat rather than dropping it.
                logger.debug("Retention enforcement failed, keeping chat: %s", e)
            t_retention_total += time.perf_counter() - t_e

            chat_group_id = data.get('groupId')
            messages = data.get('messages') or []
            version = data.get('_version') or data.get('lastActiveAt')
            delegate_meta = data.get('delegateMeta')
            open_beads = count_open_beads_for_conversation(data, data.get('id'))
            open_work_items = count_open_work_items(data.get('_work_items'))
            summary = ChatSummary(
                id=data['id'],
                title=data.get('title') or '',
                groupId=chat_group_id,
                contextIds=data.get('contextIds') or [],
                skillIds=data.get('skillIds') or [],
                additionalFiles=data.get('additionalFiles') or [],
                messageCount=len(messages) if isinstance(messages, list) else 0,
                createdAt=data.get('createdAt') or 0,
                lastActiveAt=data.get('lastActiveAt') or 0,
                delegateMeta=delegate_meta,
                branchedFrom=data.get('branchedFrom'),
                branchedAtMessageIndex=data.get('branchedAtMessageIndex'),
                branchedFromLabel=data.get('branchedFromLabel'),
                lineageKind=data.get('lineageKind'),
                handedOffTo=data.get('handedOffTo'),
                hasHandoff=isinstance(data.get('handoff'), dict),
                spawnedBy=data.get('spawnedBy') if isinstance(data.get('spawnedBy'), str) else None,
                # Read defensively: a hand-edited or pre-feature record can
                # carry a non-list flags value, and a summary build must not
                # fail the whole listing over one malformed field.
                flags=data.get('flags') if isinstance(data.get('flags'), list) else [],
                flagColor=data.get('flagColor'),
                pinned=data.get('pinned') is True,
                researchPreference=({k: v for k, v in data['researchPreference'].items()
                                     if isinstance(k, str) and isinstance(v, str)} or None)
                if isinstance(data.get('researchPreference'), dict) else None,
                openBeadCount=open_beads,
                openWorkItemCount=open_work_items,
                **({'_version': version} if version else {})
            )
            _summary_cache[path_str] = (st.st_mtime, st.st_size, summary, chat_group_id)
            built.append((chat_group_id, summary))

        t_after_loop = time.perf_counter()
        if group_id is not None:
            if group_id == "ungrouped":
                built = [(g, s) for (g, s) in built if g is None]
            else:
                built = [(g, s) for (g, s) in built if g == group_id]
        built.sort(key=lambda gs: gs[1].lastActiveAt, reverse=True)
        summaries = [s for (_g, s) in built]
        n_kept = len(summaries)
        t_sort = time.perf_counter() - t_after_loop
        t_total = time.perf_counter() - t0
        logger.debug(
            f"list_summaries: total={t_total*1000:.0f}ms "
            f"glob={t_glob*1000:.0f}ms "
            f"stat={t_stat_total*1000:.0f}ms "
            f"read={t_read_total*1000:.0f}ms "
            f"retention={t_retention_total*1000:.0f}ms "
            f"sort+filter={t_sort*1000:.0f}ms "
            f"files={n_files} kept={n_kept} "
            f"cache={n_hit}H/{n_miss}M"
        )
        return summaries
    
    def create(self, data: ChatCreate, default_context_ids: Optional[List[str]] = None, default_skill_ids: Optional[List[str]] = None) -> Chat:
        chat_id = str(uuid.uuid4())
        now = int(time.time() * 1000)
        
        # Use provided contexts or defaults
        context_ids = data.contextIds if data.contextIds is not None else (default_context_ids or [])
        skill_ids = data.skillIds if data.skillIds is not None else (default_skill_ids or [])
        
        chat = Chat(
            id=chat_id,
            # Must match the frontend placeholder string EXACTLY (capital C).
            # PLACEHOLDER_TITLES, isEmptyShell and the empty-conversation GC
            # all compare against 'New Conversation'; a differently-cased
            # value is treated as a real user-authored title and sticks.
            title=data.title or "New Conversation",
            groupId=data.groupId,
            contextIds=context_ids,
            skillIds=skill_ids,
            additionalFiles=data.additionalFiles or [],
            additionalPrompt=data.additionalPrompt,
            messages=[],
            createdAt=now,
            lastActiveAt=now
        )
        
        d = chat.model_dump()
        d["_version"] = now
        self._write_json(self._chat_file(chat_id), d)
        # Update cross-project chat index so subsequent bulk-get calls
        # can locate this chat without scanning every project's chats dir.
        try:
            from app.storage import chat_index
            chat_index.on_chat_written(chat_id, self.chats_dir.parent.name)
        except Exception as e:
            logger.debug("chat_index.on_chat_written failed: %s", e)
        return chat

    def _edit_chat(self, chat_id: str, edit, touch: bool = True) -> Optional[Chat]:
        """Apply ``edit(raw)`` to a chat record under the record lock and
        return the chat as written; None when it does not exist or expired.

        The record is read, changed and written while the lock is held, as
        the stored dict.  ``touch``, ``update`` and ``add_message`` used to
        write back a copy read before the change, outside the lock: a
        message another writer appended in between was erased, and a writer
        already inside its own read-modify-write erased this one.
        """
        from app.utils.chat_message_ops import edit_record
        seen: dict = {}

        def apply(raw: dict) -> bool:
            if self.enforcer.is_expired((raw.get("lastActiveAt") or 0) / 1000.0,
                                        "conversation_data"):
                seen["expired"] = True
                return False
            edit(raw)
            seen["raw"] = raw
            return True

        if not edit_record(self, self._chat_file(chat_id), apply, touch=touch):
            if seen.get("expired"):
                logger.info(f"Chat {chat_id} expired per retention policy, removing")
                self.delete(chat_id)
            return None
        return Chat(**seen["raw"])

    def touch(self, chat_id: str) -> Optional[Chat]:
        """Bump ``lastActiveAt`` without touching any other field.

        Used to surface non-message activity — a task card run bound
        to this chat starting, progressing, or finishing — as recency,
        so the conversation sorts to the top of the list the same way
        a new message would.  Also bumps ``_version`` so the next
        client bulk-sync sees the server copy as newer (same pattern
        as the mute endpoint in app/api/chats.py).  Returns None if
        the chat doesn't exist, matching ``update``/``add_message``.
        """
        return self._edit_chat(chat_id, lambda raw: None)
    
    def update(self, chat_id: str, data: ChatUpdate) -> Optional[Chat]:
        update_dict = data.model_dump(exclude_unset=True)
        changes: dict = {}
        for key, value in update_dict.items():
            # CWE-20: this closes the actual exploitable gap — ChatUpdate
            # carried extra="allow" (fixed separately in app/models/chat.py)
            # so model_dump(exclude_unset=True) could contain ANY client-
            # supplied key, and this bare setattr wrote it straight onto the
            # persisted Chat object (itself also extra="allow", for
            # legitimate round-tripping of unknown frontend fields on READ —
            # which made the object receptive to exactly this kind of
            # unconstrained write). Restricting to ChatUpdate's own declared
            # fields is the actual fix; removing extra="allow" is belt-and-
            # suspenders against the model changing again in the future.
            if key in type(data).model_fields:
                changes[key] = value
        return self._edit_chat(chat_id, lambda raw: raw.update(changes))

    def delete(self, chat_id: str) -> bool:
        # Retire any standalone fallback bead file for this conversation so
        # it doesn't outlive the chat.  Runs before the existence check:
        # a fallback file can exist for a chat that never synced to disk
        # (pre-sync beads), and the delete request should clear it either way.
        try:
            from app.storage.beads import remove_fallback_beads
            remove_fallback_beads(chat_id)
        except Exception as e:
            logger.debug("Bead fallback cleanup failed for %s: %s", chat_id, e)
        chat_file = self._chat_file(chat_id)
        existed = chat_file.exists()
        chat_file.unlink(missing_ok=True)
        try:
            from app.utils.tool_result_store import delete_owner
            delete_owner(chat_id)
        except Exception:
            logger.warning("Retained-result cleanup failed after chat deletion", exc_info=True)
        try:
            from app.utils import image_store
            image_store.delete_owner(chat_id)
        except Exception:
            logger.warning("Image cleanup failed after chat deletion", exc_info=True)
        if not existed:
            return False
        self._remove_orphaned_bindings(chat_id)
        # Drop from the cross-project chat index.  Stale entries would
        # self-heal on next lookup, but eager removal saves a failed
        # file-stat per stale lookup.
        try:
            from app.storage import chat_index
            chat_index.on_chat_deleted(chat_id)
        except Exception as e:
            logger.debug("chat_index.on_chat_deleted failed: %s", e)
        return True

    def _remove_orphaned_bindings(self, chat_id: str) -> None:
        """Remove ``chats/{chat_id}.bindings.json`` once the chat file is gone.

        Task bindings are per-chat pointers at cards and runs; with the chat
        deleted nothing can render them, and a lingering file also keeps the
        chat's conversation-only card from being pruned
        (``TaskCardStorage._bound_card_ids``).

        Skipped when the same chat id exists in a SIBLING project: from the
        source side that is what a move-in-progress looks like (the legacy
        client move is bulk-sync to target, then DELETE from source), and the
        bindings must stay with the card and run they point at.  GET
        /task-bindings resolves them from here for the moved conversation.
        Best-effort: a failure here must not fail the delete.
        """
        try:
            bindings = contained_path(self.chats_dir, f"{chat_id}.bindings.json")
            if not bindings.exists():
                return
            project_dir = self.chats_dir.parent
            for sibling in project_dir.parent.iterdir():
                if sibling == project_dir or not sibling.is_dir():
                    continue
                if (sibling / "chats" / f"{chat_id}.json").exists():
                    logger.debug("Keeping bindings for %s: chat now lives in %s",
                                 chat_id[:8], sibling.name)
                    return
            bindings.unlink()
        except Exception as e:
            logger.debug("Bindings cleanup failed for %s: %s", chat_id, e)

    def move_to(self, chat_id: str, target: "ChatStorage",
                target_project_id: str, note: Optional[dict] = None) -> Optional[dict]:
        """Move a chat into another project's storage.

        Returns the moved record, or None when the chat is not here.  ``note``
        (a message dict) is appended to the record in the same write.

        Replaces the client's bulk-sync-then-DELETE sequence, which could
        delete the only copy (bulk-sync drops shell conversations silently)
        and left ``chat_index`` without an entry (bulk-sync never updates
        it).  Ownership fields are rewritten: ``projectId`` to the target;
        ``isGlobal``, ``groupId`` and ``folderId`` cleared, since visibility
        and folders are per-project and a source folder id would dangle in
        the target (the client's copy path already clears it).  The
        task-bindings file is deliberately left in place, next to the card
        and run it points at — see ``_remove_orphaned_bindings``.
        """
        src = self._chat_file(chat_id)
        raw = self._read_json(src)
        if not raw:
            return None
        raw["projectId"] = target_project_id
        raw["isGlobal"] = False
        raw["groupId"] = None
        raw["folderId"] = None
        if note is not None:
            raw.setdefault("messages", []).append(note)
        raw["_version"] = int(time.time() * 1000)
        target._write_json(target._chat_file(chat_id), raw)
        src.unlink()
        try:
            from app.storage import chat_index
            chat_index.on_chat_written(chat_id, target_project_id)
        except Exception as e:
            logger.debug("chat_index.on_chat_written failed: %s", e)
        return raw
    
    def add_message(self, chat_id: str, message: Message) -> Optional[Chat]:
        """Add a message to a chat."""
        def edit(raw: dict) -> None:
            messages = raw.get("messages")
            if not isinstance(messages, list):
                messages = raw["messages"] = []
            messages.append(message.model_dump())
        return self._edit_chat(chat_id, edit)
    
    def remove_context_from_all_chats(self, context_id: str) -> None:
        """Remove a context from all chats that reference it."""
        self._drop_from_all_chats("contextIds", context_id)
    
    def remove_skill_from_all_chats(self, skill_id: str) -> None:
        """Remove a skill from all chats that reference it."""
        self._drop_from_all_chats("skillIds", skill_id)

    def _drop_from_all_chats(self, field: str, value: str) -> None:
        def edit(raw: dict) -> None:
            raw[field] = [v for v in (raw.get(field) or []) if v != value]
        for chat in self.list():
            if value in getattr(chat, field):
                # Not activity in the chat: it keeps its place in the list.
                self._edit_chat(chat.id, edit, touch=False)
