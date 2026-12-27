# Context overflow management
from typing import Optional, Dict, Any, List, Tuple, Union
import asyncio
from contextlib import asynccontextmanager

import mimetypes
import os
import os.path
import re
import signal
import sys
import time
import threading
import json
import hashlib
import uuid
import traceback
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from starlette.background import BackgroundTask
from starlette.websockets import WebSocket, WebSocketDisconnect

from fastapi import FastAPI, Request, HTTPException, APIRouter, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from langchain_core.messages import SystemMessage, HumanMessage, AIMessage
from starlette.responses import StreamingResponse
from pydantic import BaseModel, Field

# Import configuration
import app.config.models_config as config
from app.config.app_config import DEFAULT_PORT
from app.agents.models import ModelManager
from app.config.models_config import TOOL_SENTINEL_OPEN, TOOL_SENTINEL_CLOSE, DEFAULT_MAX_OUTPUT_TOKENS
from botocore.exceptions import ClientError

import uvicorn

# Initialize extensions
from app.extensions import init_extensions
init_extensions()
from app.utils.logging_utils import logger
from app.config.env_registry import ziya_env
from app.utils.error_handlers import (
    create_json_response, create_sse_error_response, 
    is_streaming_request, ValidationError, handle_request_exception,
    handle_streaming_error, sanitize_client_error
)
from app.utils.diff_utils import apply_diff_pipeline
from app.utils.diff_utils.pipeline.reverse_pipeline import apply_reverse_diff_pipeline
from app.utils.custom_exceptions import ValidationError
from app.utils.file_utils import read_file_content
from app.utils.capability_events import capability_used_event
from app.middleware import RequestSizeMiddleware, ModelSettingsMiddleware, ErrorHandlingMiddleware, HunkStatusMiddleware, StreamingMiddleware
from app.middleware.project_context import ProjectContextMiddleware
from app.utils.context_enhancer import initialize_ast_if_enabled
from app.middleware.security_headers import SecurityHeadersMiddleware
from app.middleware.continuation import ContinuationMiddleware
from app.middleware.origin_guard import is_websocket_origin_allowed

# PCAP analysis utilities
from app.utils.pcap_analyzer import analyze_pcap_file, is_pcap_supported
from app.utils.conversation_exporter import export_conversation_for_paste

# Session management API routers
from app.api import projects, contexts, skills, chats, tokens, task_cards, task_runs, task_bindings, jobs as jobs_api
from app.api import drag_helper as drag_helper_api
from app.api import bench as bench_api
from app.api import agents as agents_api
from app.api import delegates as delegates_api
from app.api import memory as memory_api
from app.api import beads as beads_api
from app.api import handoff as handoff_api
from app.api import backlog as backlog_api
from app.api import commands as commands_api
from app.api import consent as consent_api
from app.api import context_recovery as context_recovery_api
from app.api import ledger as ledger_api
from app.api import extras as extras_api
from app.api import schedules as schedules_api
from app.utils.paths import get_ziya_home
from app.utils.logging_utils import logger as app_logger

active_feedback_connections: dict[str, list[dict]] = {}  # conversation_id → list of connection dicts
 
# Track active WebSocket connections for feedback
# (Delegate streaming connections are managed by app.agents.delegate_stream_relay)

# Per-conversation feedback queue — one queue shared by every WebSocket
# connection for a conversation, with a lifetime decoupled from any single
# socket.  The old design kept a queue per connection and fanned each
# message into all of them while the executor drained only conns[0]:
# a page reload could orphan undelivered feedback inside the dead
# socket's queue, and the same message could later be re-delivered from
# a sibling connection's copy.
feedback_queues: dict[str, asyncio.Queue] = {}

# Per-conversation *pending* feedback list — the drained-but-not-yet-delivered
# staging area, shared by every concurrent stream_with_tools() generator for a
# conversation.  Previously this was closure-local per generator, so when a
# single user turn ran two generators for one conversation (e.g. the primary
# stream plus the diff-validation retry at stream_chunks), each spawned its own
# feedback monitor racing on the single shared feedback_queues[cid]; a monitor
# could pull an item into a generator that had already ended, and the
# *delivering* generator's pre-end drain (a different closure's list) never saw
# it — silently lost with no trace.  Sharing the list by conversation_id makes
# capture-closure and delivery-closure irrelevant: all of them touch one list.
pending_feedback_lists: dict[str, list] = {}

# Refcount of concurrent stream_with_tools() generators currently bound to
# each conversation_id's pending_feedback_lists entry.  Without this, an
# entry created via setdefault() is never removed, leaking one empty list
# per distinct conversation_id for the life of the server.  Decremented (and
# the entry dropped once both the refcount and the list are empty) when each
# generator exits — see StreamingToolExecutor.stream_with_tools.
pending_feedback_refcounts: dict[str, int] = {}

# time.monotonic() at which the LAST generator bound to each feedback key
# exited (refcount reached 0).  Feedback enqueued before this instant was
# aimed at a turn that is over; feedback enqueued after it belongs to the
# next turn.  Recorded by StreamingToolExecutor.stream_with_tools, read by
# discard_stale_feedback at the start of a new turn.
last_generator_exit: dict[str, float] = {}


def get_feedback_queue(conversation_id: str) -> asyncio.Queue:
    """Get or create the shared feedback queue for a conversation."""
    q = feedback_queues.get(conversation_id)
    if q is None:
        # Bounded so a consumer-less queue can't grow without limit.
        q = asyncio.Queue(maxsize=100)
        feedback_queues[conversation_id] = q
    return q


def _enqueue_feedback(conversation_id: str, item: dict) -> None:
    """Put an item on the shared queue, dropping oldest if full."""
    # Stamped so discard_stale_feedback can tell feedback aimed at a dead
    # turn from feedback typed after it ended.  setdefault: a caller that
    # already carries a stamp keeps its original instant.
    item.setdefault('_enqueued_at', time.monotonic())
    q = get_feedback_queue(conversation_id)
    if q.full():
        try:
            q.get_nowait()
        except asyncio.QueueEmpty:
            pass
    q.put_nowait(item)


def discard_stale_feedback(conversation_id: str) -> int:
    """Drop feedback left over from an EARLIER turn of ``conversation_id``.

    Both feedback stores outlive a turn on purpose: the WebSocket cleanup
    keeps a non-empty ``feedback_queues`` entry so feedback sent just before
    a page reload reaches the still-running executor, and
    ``stream_with_tools`` keeps a non-empty ``pending_feedback_lists`` entry
    so the diff-validation retry generator can deliver what the primary
    generator captured.  Neither was ever cleared at a NEW turn, so feedback
    stranded by a turn that died (which the frontend already resubmitted as
    its own turn, and which the user may since have edited away) was
    injected into whatever turn came next.

    Called at the start of a chat request.  A no-op while a generator is
    bound to the conversation (``pending_feedback_refcounts`` > 0): that is
    the reload-mid-turn case the stores exist for.  Otherwise:

      * the staged list is dropped whole -- items only get there through a
        running generator's monitor, so with none bound every entry was
        captured by a turn that has ended;
      * the queue keeps items whose ``_enqueued_at`` is after the last
        generator exit (typed between clicking Send and the server binding
        the new turn) and drops the rest.  With no exit recorded for this
        key (first turn in this process) nothing in the queue is stale.

    Returns the number of items dropped.
    """
    if not conversation_id or pending_feedback_refcounts.get(conversation_id, 0) > 0:
        return 0
    dropped = 0
    stale = pending_feedback_lists.pop(conversation_id, None)
    if stale:
        dropped += len(stale)
    q = feedback_queues.get(conversation_id)
    exit_at = last_generator_exit.get(conversation_id)
    if q is None or exit_at is None:
        return dropped
    keep = []
    while not q.empty():
        try:
            item = q.get_nowait()
        except asyncio.QueueEmpty:
            break
        stamp = item.get('_enqueued_at') if isinstance(item, dict) else None
        if stamp is not None and stamp > exit_at:
            keep.append(item)
        else:
            dropped += 1
    for item in keep:
        q.put_nowait(item)
    return dropped

# Global security stats tracker
_security_stats = {
    'total_verifications': 0,
    'successful_verifications': 0,
    'failed_verifications': 0,
    'hallucination_attempts': [],
    'last_reset': time.time()
}
_security_stats_lock = threading.Lock()

def record_verification_result(tool_name: str, is_valid: bool, error_message: str = None):
    """Record a verification result for monitoring."""
    with _security_stats_lock:
        _security_stats['total_verifications'] += 1
        if is_valid:
            _security_stats['successful_verifications'] += 1
        else:
            _security_stats['failed_verifications'] += 1
            _security_stats['hallucination_attempts'].append({
                'tool_name': tool_name,
                'error': error_message,
                'timestamp': time.time()
            })
            # Keep only last 100 attempts
            _security_stats['hallucination_attempts'] = _security_stats['hallucination_attempts'][-100:]

def _inject_task_results(processed_chat_history: List, conversation_id: str) -> None:
    r"""
    Mutate \`processed_chat_history\` in place to add synthetic system
    messages summarising any terminal task-card runs in this chat.

    Why: task-card results are persisted server-side as TaskBinding
    records (one per launch) pointing at TaskRun records.  The inline
    tile renders them visually, but the model never sees them — chat
    history sent upstream is just \`[user, assistant, ...]\`.  Without
    this injection, "what was the result of that task?" can't be
    answered because the result isn't in context.

    Placement: each binding is spliced in right after the message it
    was anchored to (matched by id against the persisted chat record).
    Bindings without an anchor (or whose anchor isn't in the persisted
    chat) are placed using \`created_at\` relative to message
    \`_timestamp\` values when available, falling back to head-of-list.

    Both terminal (done / failed / cancelled) and in-flight (running /
    queued) runs are injected.  In-flight runs are surfaced so the model
    can answer "fix the task above" mid-execution — the exact case where
    it was previously blind to a card it had just launched.  They re-inject
    each turn while running, which is acceptable for the short status line.
    """
    if not conversation_id:
        return
    try:
        from app.context import get_project_root_or_none
        from app.storage.projects import ProjectStorage
        from app.storage.chats import ChatStorage
        from app.storage.task_bindings import TaskBindingStorage
        from app.storage.task_runs import TaskRunStorage
        from app.storage.task_cards import TaskCardStorage
        from app.utils.paths import get_ziya_home, get_project_dir
    except ImportError:
        return

    project_root = get_project_root_or_none() or ziya_env("ZIYA_USER_CODEBASE_DIR")
    if not project_root:
        return

    try:
        ziya_home = get_ziya_home()
        project = ProjectStorage(ziya_home).get_by_path(project_root)
        if not project:
            return
        project_dir = get_project_dir(project.id)
        chat_storage = ChatStorage(project_dir)
        chat = chat_storage.get(conversation_id)
        if not chat:
            return
        binding_storage = TaskBindingStorage(project_dir)
        bindings = binding_storage.list_for_chat(conversation_id)
        if not bindings:
            return
        run_storage = TaskRunStorage(project_dir)
        card_storage = TaskCardStorage(project_dir)
    except Exception as e:
        logger.debug(f"_inject_task_results: lookup failed: {e}")
        return

    # Build a map: persisted_message_id → index in processed_chat_history.
    # The wire format strips ids, but persisted chat.messages and
    # processed_chat_history share the same role sequence, so a 1:1
    # index mapping is reliable when lengths match.
    persisted_msgs = list(chat.messages or [])
    id_to_idx: Dict[str, int] = {}
    if len(persisted_msgs) == len(processed_chat_history):
        for i, m in enumerate(persisted_msgs):
            mid = getattr(m, 'id', None)
            if mid:
                id_to_idx[mid] = i

    # Each entry: (insertion_index, synthetic_message_dict)
    inserts: List[tuple] = []
    for binding in bindings:
        try:
            run = run_storage.get(binding.run_id)
        except Exception as e:
            logger.debug("run_storage.get(%s) failed: %s", binding.run_id, e)
            run = None
        if not run:
            continue
        # Inject terminal AND in-flight runs.  A running/queued card is
        # exactly the case the model needs to see when the user asks
        # "fix the task above" mid-execution — skipping it was why the
        # model reported being blind to a card it had just launched.
        is_terminal = run.status in ("done", "failed", "cancelled")
        artifact = getattr(run, 'artifact', None)
        # In-flight runs legitimately have no artifact yet; a terminal
        # run without one is degenerate (crashed before set_artifact)
        # but still worth a one-line status note.
        summary = (getattr(artifact, 'summary', None) or "").strip() if artifact else ""
        decisions = list(getattr(artifact, 'decisions', None) or []) if artifact else []
        # Card name (best-effort; missing card → fall back to id)
        card_name = binding.card_id
        try:
            card = card_storage.get(binding.card_id)
            if card and card.name:
                card_name = card.name
        except Exception as e:
            logger.debug("Card name lookup failed for %s: %s", binding.card_id, e)

        verb = "completed" if is_terminal else "is running"
        body_lines = [f'[Task Card "{card_name}" {verb} — status: {run.status}]']
        if summary:
            body_lines.append(f"Summary: {summary}")
        if decisions:
            body_lines.append("Decisions:")
            for d in decisions[:8]:
                body_lines.append(f"  - {d}")
        synth = {"role": "system", "content": "\n".join(body_lines)}

        # Determine insertion index.
        idx = None
        if binding.anchor_message_id and binding.anchor_message_id in id_to_idx:
            idx = id_to_idx[binding.anchor_message_id] + 1
        else:
            # Chronological splice: the END of the turn that created the
            # binding.  A model-staged binding is timestamped between the
            # prompt and the reply that staged it, so "last message at or
            # before created_at" put it at the start of the turn.  Same
            # rule as the frontend's taskBindingPlacement.ts.
            from app.utils.binding_placement import unanchored_insert_index
            idx = unanchored_insert_index(
                processed_chat_history, binding.created_at or 0)
        inserts.append((idx, synth))

    # Apply inserts in descending index order so earlier insertions
    # don't shift later ones.
    for idx, synth in sorted(inserts, key=lambda p: p[0], reverse=True):
        if 0 <= idx <= len(processed_chat_history):
            processed_chat_history.insert(idx, synth)


def build_messages_for_streaming(question: str, chat_history: List, files: List, conversation_id: str, use_langchain_format: bool = False, system_prompt_addition: str = "", model_override: Optional[str] = None, skill_catalog_names: "set | None" = None, research_mode: Any = None, background: bool = False, previous_turn_mode: Any = None) -> List:
    """
    Build messages for streaming using the extended prompt template.
    This centralizes message construction to avoid duplication.
    """
    logger.debug(f"🔍 FUNCTION_START: build_messages_for_streaming called with {len(files)} files")

    # Merge in files the MODEL pinned via context_add_file.  Two channels
    # feed a turn's context: the user's file-tree selection arrives as
    # `files`, while model-pinned files live on the chat record's
    # additionalFiles.  Only the first was ever read here, so
    # context_add_file's persistence was inert (its ephemeral inline read
    # was the sole delivery), context_remove_file was a no-op, and
    # context_list_files reported files as in-context that were not.
    #
    # This is the one choke point shared by every caller — web
    # (chat_endpoint), CLI (CLI._build_messages) and delegates
    # (DelegateManager) — and it already receives conversation_id, so
    # fixing it here covers all three.  Mirrors _inject_task_results
    # below, which loads the same record for the same reason.
    #
    # No token filtering on this path: context_add_file enforces the
    # per-file limit at WRITE time (see app/mcp/tools/context_management),
    # so anything already stored was deliberate.  Filtering here would
    # silently drop a file the model explicitly asked for.
    try:
        from app.utils.chat_context_files import (
            apply_context_exclusions, get_context_exclusions,
            get_model_pinned_files, merge_context_files,
        )
        # What the window (or the CLI) selected for this turn, as
        # context_list_files reports it.
        from app.utils.chat_spawn import note_turn_files
        # Not for a background turn (app/utils/background_turn.py): it runs
        # beside the conversation's own turn and keeps none of its records.
        if not background:
            note_turn_files(conversation_id, files)
        # Selected files the model removed with context_remove_file stay
        # out of this conversation.  Applied before the merge below: a
        # file on the record is never dropped.
        _excluded = get_context_exclusions(conversation_id)
        if _excluded:
            files, _dropped = apply_context_exclusions(files, _excluded)
            if _dropped:
                logger.info(f"📎 MODEL_CONTEXT: left out {len(_dropped)} selected "
                            f"file(s) the model removed: {_dropped}")
        _model_files = get_model_pinned_files(conversation_id)
        if _model_files:
            files, _added = merge_context_files(files, _model_files)
            if _added:
                logger.info(f"📎 MODEL_CONTEXT: merged {len(_added)} model-pinned "
                            f"file(s) into context: {_added}")
    except Exception as e:
        logger.warning(f"Model-pinned file merge failed (non-fatal): {e}")

    # Handoff prelude, split for prompt caching (design/conversation-handoff.md,
    # app/utils/handoff_prelude.split_handoff_prelude).  The STABLE part — a
    # continuation's inherited document + predecessor ids — joins the system
    # prompt here.  The VOLATILE part (live open beads, the living draft the
    # model merges into every turn, the pressure nudge) is held and appended
    # to the final user message after assembly, below: providers put the
    # cache marker on the system block, so anything that changes per turn
    # inside it re-bills the whole prefix.  Same choke-point rationale as the
    # model-pinned merge above.  No-op (one JSON read) for every other
    # conversation.
    _handoff_turn_part = ""
    try:
        from app.utils.handoff_prelude import split_handoff_prelude, join_prelude
        _handoff_sys_part, _handoff_turn_part = split_handoff_prelude(conversation_id)
        system_prompt_addition = join_prelude(system_prompt_addition, _handoff_sys_part)
    except Exception as e:
        logger.warning(f"Handoff prelude injection failed (non-fatal): {e}")

    # Files this conversation wrote that are too large to include
    # (app/utils/auto_context.py).  Per-turn state, so it rides with the
    # volatile turn part on the final user message, never the cached system
    # prompt.
    try:
        from app.utils.auto_context import format_tracked_files_notice
        _tracked_notice = format_tracked_files_notice(conversation_id)
        if _tracked_notice:
            _handoff_turn_part = "\n\n".join(
                p for p in (_handoff_turn_part, _tracked_notice) if p)
    except Exception as e:
        logger.warning(f"Tracked-file notice failed (non-fatal): {e}")

    # Budget for the files the system added (inherited from a spawning
    # conversation, written by this one, added by the model).  Over the
    # project's system_context_ratio the stalest are set aside as one-line
    # handles; the notice rides with the volatile turn part.  See
    # app/utils/context_budget.py and design/context-scopes.md.
    try:
        from app.utils.context_budget import apply_for_turn
        files, _budget_notice = apply_for_turn(
            conversation_id, files, question, chat_history, model_override=model_override)
        if _budget_notice:
            _handoff_turn_part = "\n\n".join(
                p for p in (_handoff_turn_part, _budget_notice) if p)
    except Exception as e:
        logger.warning(f"Context budget failed (non-fatal): {e}")

    # References this conversation depends on -- URLs, files, PDFs, other
    # threads it pinned or that tools picked up (design/conversation-
    # references.md).  Link-only, one line each; per-turn like the tracked
    # files above, so it rides on the final user message.
    try:
        from app.utils.conversation_references import format_references_notice, turn_index
        _refs_notice = format_references_notice(
            conversation_id, None, turn_index(chat_history))
        if _refs_notice:
            _handoff_turn_part = "\n\n".join(
                p for p in (_handoff_turn_part, _refs_notice) if p)
    except Exception as e:
        logger.warning(f"References notice failed (non-fatal): {e}")

    # SDO-183: Strip hidden characters from user input before it reaches the model.
    # This prevents Unicode tag smuggling attacks where invisible instructions
    # are embedded in user prompts.
    from app.mcp.response_validator import sanitize_text
    question = sanitize_text(question)

    def format_content_with_images(text_content: str, images: List[dict] = None):
        """
        Format message content with images for Claude API.
        Returns either a string (text-only) or a list of content blocks (with images).
        """
        if not images:
            return text_content
        
        # Multi-modal format: list of content blocks
        content_blocks = []
        
        # Add images first (Claude processes images before text typically)
        for img in images:
            content_blocks.append({
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": img.get('mediaType', 'image/jpeg'),
                    "data": img.get('data')
                }
            })
            logger.debug(f"🖼️ Added image: {img.get('filename', 'unnamed')} ({img.get('mediaType')})")
        
        # Add text content after images
        if text_content and text_content.strip():
            content_blocks.append({
                "type": "text",
                "text": text_content
            })
        
        logger.info(f"🖼️ Formatted content with {len(images)} images and text: {len(text_content)} chars")
        return content_blocks

    # Always use precision prompt system
    from app.utils.precision_prompt_system import precision_system
    from app.agents.prompts_manager import get_model_info_from_config

    model_info = get_model_info_from_config()
    # Per-request model pin (per-conversation / per-project): re-point the
    # prompt metadata at the pinned model so family-specific prompt
    # extensions follow the model that will actually stream, not the
    # global default (see app/utils/model_override.py).
    if model_override:
        from app.utils.model_override import apply_model_info_override
        model_info = apply_model_info_override(model_info, model_override)
    request_path = "/streaming_tools"  # Default for streaming
    
    # Images the user attached to already-answered messages become handle
    # notes, as rendered images do (app/utils/image_thumbnails.py).  Left
    # alone for a model without vision.
    try:
        from app.utils import image_thumbnails as _image_thumbnails
        if _image_thumbnails.model_sees_images(model_info):
            chat_history = _image_thumbnails.age_client_images(chat_history, conversation_id)
    except Exception as e:
        logger.warning(f"Attached images not aged (non-fatal): {e}")

    # Process chat history to format images properly
    processed_chat_history = []
    for msg in chat_history:
        if isinstance(msg, dict):
            content = msg.get('content', '')
            images = msg.get('images')
            formatted_content = format_content_with_images(content, images)
            
            processed_chat_history.append({
                'type': msg.get('type', 'human'),
                'content': formatted_content,
                # Preserve per-message timestamp (epoch ms) so the precision
                # prompt system can expose elapsed-time context to the model.
                '_timestamp': msg.get('_timestamp')
            })
        elif isinstance(msg, (list, tuple)):
            # Handle tuple format: [role, content] or [role, content, images_json]
            if len(msg) == 2:
                role, content = msg
                processed_chat_history.append({
                    'type': role,
                    'content': content
                })
            elif len(msg) == 3:
                # 3-element tuple with images: [role, content, images_json]
                role, content, images_json = msg
                
                try:
                    # Parse the images JSON
                    images = json.loads(images_json) if isinstance(images_json, str) else images_json
                    
                    # Format content with images
                    formatted_content = format_content_with_images(content, images)
                    
                    processed_chat_history.append({
                        'type': role,
                        'content': formatted_content
                    })
                    logger.info(f"🖼️ Processed message with {len(images)} images from tuple format")
                except (ValueError, TypeError, KeyError) as e:
                    logger.error(f"Error processing images from tuple: {e}")
                    # Fallback: add without images
                    processed_chat_history.append({'type': role, 'content': content})
        else:
            processed_chat_history.append(msg)

    # The images rendered in the reply the user is answering: their reduced
    # copies go on the current question, below, for this turn only.  In
    # history a rendered image is a note with its handle
    # (app/utils/image_thumbnails.py).
    _trailing_image_ids: List[str] = []
    try:
        from app.utils import image_thumbnails as _image_thumbnails
        if _image_thumbnails.model_sees_images(model_info):
            _trailing_image_ids = _image_thumbnails.last_reply_image_ids(processed_chat_history)
    except Exception as e:
        logger.warning(f"Last reply's images not found (non-fatal): {e}")

    # Muted messages are not sent, but they stay on the record, where
    # chat_read and recall_tributary read them.  Plan a short note for each
    # muted run (record indices, tb-… handles of its tool hunts) against the
    # history as the browser sent it, before the rewrite below changes the
    # text the alignment probes; apply it after.  See
    # app/utils/muted_handles.py.
    _muted_notes: Dict[int, List[str]] = {}
    try:
        from app.utils import muted_handles as _muted_handles
        _record_msgs = _muted_handles.load_record_messages(conversation_id)
        if _record_msgs:
            _muted_notes = _muted_handles.plan_notes(
                conversation_id, _record_msgs, processed_chat_history)
    except Exception as e:
        logger.warning(f"Muted-message notes not planned (non-fatal): {e}")

    # Rewrite rendered tool-result blocks in assistant history.  The
    # ````tool:…|…|syntax fences and TOOL_BLOCK_START JSON the frontend
    # persists into message.content are a display encoding; replayed
    # verbatim, turn after turn, they teach the model to *write* tool
    # output as text instead of calling the tool (df488630 turn 47).
    # Bodies are kept whole except where provably redundant with a LATER
    # result (contextManagement.elide_redundant_tool_results); with that
    # off the rewrite is a pure function of each message and cached history
    # prefixes are unaffected.  See app/utils/tool_history_rewrite.py and
    # design/tool-result-aging.md.
    # conversation_id lets the tributary-fold gate read this conversation's
    # recorded context pressure (record_context_pressure below and in the
    # executor) and record what this replay's folds saved for the next turn.
    try:
        from app.utils.tool_history_rewrite import rewrite_tool_history
        processed_chat_history = rewrite_tool_history(
            processed_chat_history, conversation_id=conversation_id,
            record_savings=not background)
    except Exception as e:
        logger.warning(f"Tool-history rewrite failed (non-fatal): {e}")

    # The rewrite keeps one entry per message, so the planned indices still
    # hold.  Applied before task-result injection, which inserts entries.
    if _muted_notes:
        try:
            from app.utils.muted_handles import apply_notes as _apply_muted_notes
            processed_chat_history = _apply_muted_notes(
                processed_chat_history, _muted_notes)
        except Exception as e:
            logger.warning(f"Muted-message notes not applied (non-fatal): {e}")

    # Inject task-run results as synthetic system messages so the model
    # can see what task cards were launched in this chat and how they
    # finished.  Without this, task results live only in the inline
    # tile UI — completely invisible to the model on subsequent turns.
    try:
        _inject_task_results(processed_chat_history, conversation_id)
    except Exception as e:
        logger.warning(f"Task-result injection failed (non-fatal): {e}")

    # Extract conversation start timestamp from first message
    conv_start_ts = None
    for msg in processed_chat_history:
        if isinstance(msg, dict):
            ts = msg.get('_timestamp')
            if ts:
                conv_start_ts = ts
                break

    # Use precision system for 100% equivalence
    messages = precision_system.build_messages(
        request_path=request_path,
        model_info=model_info,
        files=files,
        question=question,
        chat_history=processed_chat_history,
        system_prompt_addition=system_prompt_addition,
        conv_start_ts=conv_start_ts,
        conversation_id=conversation_id,
        skill_catalog_names=skill_catalog_names,
        research_mode=research_mode,
        previous_turn_mode=previous_turn_mode,
    )

    logger.debug(f"🎯 PRECISION_SYSTEM: Built {len(messages)} messages with {len(files)} files preserved")
    
    # Context pressure for the handoff nudge (design/conversation-handoff.md).
    # Measured on what was actually assembled and cached in-process for the
    # NEXT turn's prelude — one turn stale, never written to the chat record.
    # A chars/4 estimate: a 70% threshold does not justify a tokenizer pass
    # over the whole context every turn.
    try:
        from app.agents.models import ModelManager
        from app.utils.handoff_prelude import (
            estimate_messages_tokens, messages_text_chars, record_context_pressure)
        _mcfg = ModelManager.get_model_config(
            model_info.get("endpoint"), model_info.get("model_name")) or {}
        # Same ceiling the frontend bar uses (TokenCountDisplay: the user's
        # Max Input Tokens setting first, static token_limit as fallback).
        # Against token_limit alone a 1M-context model never nudges while the
        # bar sits at 90% of the user's configured 200k.
        _limit = (ModelManager.get_model_settings().get("max_input_tokens")
                  or _mcfg.get("token_limit"))
        if _limit and not background:
            record_context_pressure(conversation_id, estimate_messages_tokens(messages),
                                    int(_limit), chars=messages_text_chars(messages))
    except Exception as e:
        logger.debug(f"Context-pressure measurement skipped: {e}")

    # Volatile handoff part → final user message (see the split above).  Must
    # run before the image injection below, which re-wraps that message's
    # content into blocks; the appender handles both shapes regardless.
    if _handoff_turn_part:
        try:
            from app.utils.handoff_prelude import append_handoff_turn_prelude
            if append_handoff_turn_prelude(messages, _handoff_turn_part):
                logger.debug("⇢ handoff turn prelude appended to final user message")
        except Exception as e:
            logger.warning(f"Handoff turn prelude append failed (non-fatal): {e}")

    # Inject image content blocks for raster image files selected in the
    # file context tree.  These can't go in the system prompt (text-only),
    # so we append them to the last user message as multi-modal blocks.
    if files:
        from app.utils.file_utils import read_image_as_base64
        context_image_blocks = []
        for fpath in files:
            result = read_image_as_base64(fpath)
            if result:
                data, media_type = result
                context_image_blocks.append({
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": media_type,
                        "data": data,
                    }
                })
                logger.debug(f"🖼️ File context image: {fpath} ({media_type})")
        if context_image_blocks:
            # Find the last user message and convert its content to multi-modal
            for msg in reversed(messages):
                if isinstance(msg, dict) and msg.get("role") == "user":
                    text = msg["content"] if isinstance(msg["content"], str) else msg["content"]
                    msg["content"] = context_image_blocks + [{"type": "text", "text": text if isinstance(text, str) else str(text)}]
                    break
            logger.info(f"🖼️ Injected {len(context_image_blocks)} file-context images into user message")

    # Reduced copies of the images in the reply just before this question,
    # for this turn.  Next turn this message is its text alone.
    try:
        from app.utils import image_thumbnails
        _thumbs = image_thumbnails.thumbnail_blocks(_trailing_image_ids, conversation_id)
        if image_thumbnails.attach_to_last_user(messages, _thumbs):
            logger.debug(f"🖼️ Attached {(len(_thumbs) - 1) // 2} image thumbnail(s) "
                         "to the current user message")
    except Exception as e:
        logger.warning(f"Image thumbnails not attached (non-fatal): {e}")

    # Log if any messages contain images
    image_message_count = sum(1 for msg in messages if isinstance(msg.get('content'), list))
    if image_message_count > 0:
        logger.info(f"🖼️ MULTI_MODAL: {image_message_count} messages contain images")

    # Convert to LangChain format if needed
    if use_langchain_format:
        langchain_messages = []
        for msg in messages:
            if isinstance(msg, dict) and "role" in msg:
                content = msg["content"]
                
                # Handle both string and list content (multi-modal)
                if msg["role"] == "system":
                    langchain_messages.append(SystemMessage(content=content))
                elif msg["role"] == "user":
                    langchain_messages.append(HumanMessage(content=content))
                elif msg["role"] == "assistant":
                    langchain_messages.append(AIMessage(content=content))
        return langchain_messages

    return messages

# MCP tool objects (LangChain StructuredTool wrappers) are stateless config — cache them.
# Invalidated automatically after 30 s so tool additions/removals are picked up quickly.
_mcp_tools_cache: list = []
_mcp_tools_cache_ts: float = 0.0
_MCP_TOOLS_CACHE_TTL: float = 30.0

# Event loop reference for cross-thread async scheduling (set during lifespan startup)
_main_event_loop = None

# Use configuration from config module
# For model configurations, see app/config.py
    
# Define lifespan context manager before app creation
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan context manager for startup and shutdown events.
    
    CRITICAL: This must return quickly to allow the server to start accepting requests.
    All heavy initialization is deferred to background tasks.
    """
    # Capture the main event loop so background threads (file watcher, etc.)
    # can schedule async coroutines via run_coroutine_threadsafe.
    global _main_event_loop
    _main_event_loop = asyncio.get_running_loop()
    _set_folder_service_event_loop(_main_event_loop)

    # Shorter GIL switch interval: with the default 5 ms, every file call on
    # the event loop waits up to 5 ms whenever any thread is CPU-bound
    # (app/utils/gil_tuning.py).
    try:
        from app.utils.gil_tuning import tighten_switch_interval
        tighten_switch_interval()
    except Exception as e:  # noqa: BLE001 — tuning must never block startup
        app_logger.debug(f"GIL switch interval left at its default: {e}")

    # In-process stack dump on SIGUSR1: `kill -USR1 <pid>` writes every
    # thread's Python stack to stderr.  This is the py-spy substitute for
    # attributing a stall: py-spy's ptrace attach segfaulted the server on
    # macOS before it reached the blocked state, and an HTTP debug route
    # cannot answer while the thing it would describe is blocking requests.
    # faulthandler dumps from a C signal handler without taking the GIL, so
    # it works precisely when nothing else does.  SIGUSR1's default action
    # is to terminate the process, so registering is strictly safer.
    try:
        import faulthandler as _fh
        import signal as _sig
        if hasattr(_sig, "SIGUSR1"):
            _fh.register(_sig.SIGUSR1, all_threads=True, chain=False)
    except Exception as e:  # noqa: BLE001 — diagnostics must never block startup
        app_logger.debug(f"faulthandler SIGUSR1 registration skipped: {e}")

    # Stall watchdog (ZIYA_STALL_DUMP=<seconds>): logs one all-thread stack
    # dump plus the to_thread executor census per stall episode, from a
    # daemon thread via sys._current_frames().  Replaces the two dumpers
    # above for attribution: both crashed the server on this machine.
    try:
        from app.utils.stall_watchdog import start_from_env as _start_stall_watchdog
        _start_stall_watchdog(_main_event_loop)
    except Exception as e:  # noqa: BLE001
        app_logger.debug(f"stall watchdog not started: {e}")

    # Continuous event-loop lag, reported by /api/debug/threads and in
    # stall reports (app/utils/responsiveness.py).  Always on: one timer.
    try:
        from app.utils.responsiveness import start_loop_lag
        start_loop_lag()
    except Exception as e:  # noqa: BLE001
        app_logger.debug(f"loop lag measurement not started: {e}")

    # Opt-in event-loop stall detector: ZIYA_DEBUG_LOOP=1
    #
    # Diagnoses "server serves nothing for N seconds" symptoms. Any callback or
    # coroutine step occupying the loop longer than the threshold is logged with
    # the responsible function and source location, which names a blocking sync
    # call inside an async handler instead of leaving it to inspection.
    #
    # Not enabled by default: debug mode adds per-call overhead and enables
    # slow-coroutine tracking loop-wide.
    if os.environ.get("ZIYA_DEBUG_LOOP") == "1":
        import logging as _dbg_logging

        try:
            _threshold = float(os.environ.get("ZIYA_DEBUG_LOOP_THRESHOLD", "0.5"))
        except ValueError:
            _threshold = 0.5
        _main_event_loop.set_debug(True)
        _main_event_loop.slow_callback_duration = _threshold
        # asyncio reports slow callbacks on its own logger at WARNING. Ensure a
        # root-logger configuration that raised the level cannot mute them.
        _aio_log = _dbg_logging.getLogger("asyncio")
        _aio_log.setLevel(_dbg_logging.WARNING)
        _aio_log.propagate = True
        app_logger.warning(
            f"⏱️  Event-loop debug ENABLED — callbacks slower than {_threshold}s "
            f"will be logged by the 'asyncio' logger. Unset ZIYA_DEBUG_LOOP to "
            f"disable (adds per-call overhead)."
        )

    # Initialize Ziya home directory
    ziya_home = get_ziya_home()
    app_logger.info(f"Ziya home directory initialized at {ziya_home}")

    # First-run discoverability: MCPManager._find_config_file() returns None
    # when no mcp_config.json exists anywhere in its search path, so a new
    # user has no artifact on disk showing where MCP servers are declared or
    # what an entry looks like. Seed an inert, self-documenting file with an
    # empty "mcpServers" and a commented-by-convention example block.
    # Unconditional on ZIYA_ENABLE_MCP: a user who started with --no-mcp and
    # later wants servers needs the file to already be there, and seeding it
    # starts nothing. Never fatal — ensure_mcp_config_seed swallows its own
    # errors and an existing file is left untouched.
    try:
        from app.utils.mcp_config_seed import ensure_mcp_config_seed
        ensure_mcp_config_seed()
    except Exception as e:
        app_logger.debug(f"MCP config seed skipped: {e}")
    
    # Startup - spawn background tasks for heavy initialization
    
    # MCP initialization - run in background to not block server startup
    if ziya_env("ZIYA_ENABLE_MCP"):
        # Start MCP initialization in background - don't await.  The handle
        # is kept so shutdown can cancel it: otherwise shutdown waits on the
        # manager's lifecycle lock until every server has connected, and the
        # task then announces "all systems ready" in the middle of shutdown.
        _startup_state["mcp_init"] = asyncio.create_task(_initialize_mcp_background())
    else:
        logger.info("MCP integration is disabled.")
    
    # Start encryption key rotation monitor in background
    asyncio.create_task(_monitor_key_rotation())
    
    # Start folder cache warming in background - don't block server startup
    # REMOVED: The startup scan was wasted work — the frontend triggers a
    # project-specific scan when it connects, and the two caches were
    # split-brained so the startup result was often ignored anyway.
    global _folder_ready
    _folder_ready = True
    
    # Memory system background initialization — only when --memory is active
    if ziya_env("ZIYA_ENABLE_MEMORY"):
        asyncio.create_task(_initialize_memory_background())

    # Periodic cleanup of stale delegate plans and prompt cache
    asyncio.create_task(_periodic_memory_cleanup())

    # Header update chip (app/utils/update_watch.py): notices a newer
    # installed version and restarts into it when nothing is running.
    # Only for a server started by app.main.start_server, which performs
    # the restart; a test client or embedded app has nothing to exec.
    from app.utils import update_watch as _update_watch
    if _update_watch.server_attached():
        asyncio.create_task(_update_watch.run_forever())

    # Server-started turns the previous process left running (a crash, a
    # kill, the machine losing power) are marked interrupted, so their
    # rows show a warning instead of nothing (app/utils/server_turn.py).
    # Off the loop; never raises.
    try:
        from app.utils.server_turn import mark_interrupted_server_turns
        asyncio.create_task(asyncio.to_thread(mark_interrupted_server_turns))
    except Exception as e:
        logger.warning(f"Interrupted-turn sweep failed to start (non-fatal): {e}")

    # Trees of chat_spawn(report=true) conversations a previous process left
    # unfinished are taken over, and the supervisor's sweep begins
    # (app/utils/spawn_supervisor.py).  start() never raises.
    try:
        from app.utils import spawn_supervisor
        asyncio.create_task(spawn_supervisor.start())
    except Exception as e:
        logger.warning(f"Spawn supervisor failed to start (non-fatal): {e}")

    # Optional extras after an upgrade (app/utils/extras_registry.py): adopt
    # extras found installed as opted in, and re-install any opted-in extra
    # that has gone missing and needs no sudo (a Playwright bump moves the
    # Chromium build; pip has no post-install step to follow it).  Runs off
    # the loop; failures are logged, never raised.
    try:
        from app.utils.extras_registry import reconcile_background
        asyncio.create_task(reconcile_background())
    except Exception as e:
        logger.warning(f"Extras reconcile failed to start (non-fatal): {e}")

    # Task-card scheduler — fires scheduled cards on interval / at /
    # daily_at / cron.  Single-writer across multiple servers via a
    # ~/.ziya/scheduler.lock heartbeat file.
    try:
        from app.agents.task_scheduler import start_scheduler
        start_scheduler()
    except Exception as e:
        logger.warning(f"Task scheduler failed to start (non-fatal): {e}")

    # Managed jobs (design/job-runner.md): re-attach jobs that outlived the
    # previous server.  The wrapper is independent of this process, so a
    # job directory with no status.json and a live wrapper pid (start time
    # matching) is still ``running``; one whose wrapper is gone is ``lost``.
    # Only the launch project is known here; other projects are scanned on
    # first use by JobManager._ensure_scanned.  The first scan reads every
    # job.json (2,773 in one project); on the event loop that stalled
    # startup (stall report of 2026-12-06), so it runs in a worker thread
    # and startup does not wait for it.  A job call that comes first scans
    # by itself; scan attaches each job once, under the manager's lock.
    async def _reattach_jobs() -> None:
        try:
            from app.jobs.manager import get_job_manager
            _root = os.environ.get("ZIYA_USER_CODEBASE_DIR") or os.getcwd()
            _n = await asyncio.to_thread(get_job_manager().scan, _root)
            if _n:
                logger.info(f"🧵 re-attached {_n} managed job record(s) under {_root}")
        except Exception as e:  # noqa: BLE001 -- never block startup
            logger.debug(f"Managed job re-attach skipped: {e}")

    asyncio.create_task(_reattach_jobs())

    # Task-run zombie reconciliation.  A TaskRun is launched as a
    # fire-and-forget asyncio task; if the server is restarted (or
    # crashes) mid-flight, the on-disk status stays "running" forever
    # and the cancel button is a no-op because no live executor exists
    # to honor the cancel flag.  At startup, sweep every project's
    # task_runs/ directory and mark stranded "running"/"queued"/"paused"
    # rows "held" (reason "server_restart") with the block they stopped
    # in, so the recovery banner can offer resume-from-block.  Rows whose
    # executor lock is held by a live sibling server are left alone.
    # It reads every run record of every project (1,565 records, 1.4 GB in
    # one install); on the event loop that stalled startup (stall report of
    # 2026-12-06), so it runs in a worker thread.  It is still awaited
    # before ``yield``: no run is launched until it has finished.
    _restart_held: list = []

    def _reconcile_task_runs() -> int:
        from pathlib import Path as _Path
        from app.storage.task_runs import TaskRunStorage
        from app.utils.paths import get_ziya_home as _get_ziya_home

        projects_root = _Path(_get_ziya_home()) / "projects"
        total_reconciled = 0
        if not projects_root.exists():
            return 0
        for project_dir in projects_root.iterdir():
            if not project_dir.is_dir():
                continue
            runs_dir = project_dir / "task_runs"
            if not runs_dir.exists():
                continue
            try:
                storage = TaskRunStorage(project_dir)
                _held: list = []
                n = storage.reconcile_stale_runs(_held)
                _restart_held.extend(
                    {**h, "project_id": project_dir.name} for h in _held)
                if n:
                    logger.info(
                        f"Reconciled {n} stranded task run(s) in {project_dir.name}"
                    )
                    total_reconciled += n
            except Exception as e:
                logger.warning(f"Reconciliation failed for {project_dir.name}: {e}")
        return total_reconciled

    try:
        total_reconciled = await asyncio.to_thread(_reconcile_task_runs)
        if total_reconciled:
            logger.info(f"Task-run reconciliation: {total_reconciled} total marked held")
    except Exception as e:
        logger.warning(f"Task-run reconciliation skipped: {e}")

    # Runs the restart held are resumed at the block they stopped in, in
    # the background (app/agents/task_run_restart_resume.py).  A scheduled
    # fire is left to the scheduler, which continues its own.
    if _restart_held:
        try:
            from app.agents import task_run_restart_resume
            task_run_restart_resume.start(_restart_held)
        except Exception as e:
            logger.warning(f"Task-run restart resume failed to start (non-fatal): {e}")

    # Background warm-up of the chat summary caches, followed by the
    # cross-project chat-integrity check (shadow-copy detection; warn-only
    # unless ZIYA_AUTO_RECONCILE_CHATS is set).  Both walk every chat file
    # in every project.  The integrity check used to run synchronously here,
    # BEFORE `yield`, so on a large workspace (1.7k encrypted chats, 459MB)
    # the server accepted no connections until a full scan finished — and
    # then the first /chats request repeated the whole scan against a cold
    # _summary_cache and blew the client's 25s deadline, leaving an empty
    # sidebar.  Now: connections are accepted immediately, the caches warm
    # in a daemon thread so the first list request is cheap, and the
    # integrity walk follows once they are.  See app/utils/startup_warmup.py.
    try:
        from app.utils.chat_integrity import run_startup_check
        from app.utils.paths import get_ziya_home as _get_ziya_home_ci
        from app.utils.startup_warmup import start_background_warmup
        start_background_warmup(_get_ziya_home_ci(), integrity_check=run_startup_check)
    except Exception as e:
        logger.warning(f"Chat summary warm-up / integrity check skipped: {e}")

    # Register deferred plugin routes (plugins may have loaded before server)
    if ziya_env('ZIYA_LOAD_INTERNAL_PLUGINS'):
        try:
            for module_name in ['plugins', 'internal.plugins']:
                if module_name in sys.modules:
                    mod = sys.modules[module_name]
                    if hasattr(mod, 'register_deferred_routes'):
                        mod.register_deferred_routes(app)
                    break
        except (ImportError, AttributeError, RuntimeError) as e:
            logger.warning(f"Could not register deferred plugin routes: {e}")

    # macOS native drag helper: lets a diagram/table dragged out of the chat
    # drop into Slack desktop as a file.  No-op unless on macOS with pyobjc
    # installed (ziya-install-extras --drag); ZIYA_NATIVE_DRAG=0 disables.
    try:
        from app.utils.drag_pasteboard_helper import get_supervisor as _drag_sup
        if not _drag_sup().start():
            logger.debug("native drag helper not available on this platform/install")
    except Exception as e:  # noqa: BLE001 — never block startup on a convenience
        logger.warning(f"native drag helper not started: {e}")

    logger.info("=" * 80)
    logger.info("📋 Background tasks running:")
    if ziya_env("ZIYA_ENABLE_MCP"):
        logger.info("   🔧 MCP server initialization")
    logger.info("   📂 Folder structure scanned on first client connection")
    if ziya_env("ZIYA_ENABLE_MEMORY"):
        logger.info("   🧠 Memory embedding backfill + knowledge organization")
    logger.info("=" * 80)
    
    yield
    
    # Shutdown: run swarm scratch GC for all known project roots
    try:
        from app.agents.swarm_scratch import _instances as scratch_instances
        for scratch_mgr in scratch_instances.values():
            cleaned = scratch_mgr.gc_stale_tasks(max_age_hours=48)
            if cleaned:
                logger.info(f"🗑️ Shutdown GC: cleaned {len(cleaned)} stale task dir(s)")
    except (ImportError, OSError, RuntimeError) as e:
        logger.warning(f"Swarm scratch GC during shutdown: {e}")

    # Shutdown - cleanup
    logger.info("🛑 Shutting down gracefully...")
    _startup_state["shutting_down"] = True
    # MCP startup still connecting holds the manager lock that
    # mcp_manager.shutdown() needs; cancel it rather than wait for it to
    # finish connecting servers that are about to be disconnected.
    _mcp_init = _startup_state.get("mcp_init")
    if _mcp_init is not None and not _mcp_init.done():
        _mcp_init.cancel()
        await asyncio.wait({_mcp_init}, timeout=5.0)
        logger.info("MCP startup cancelled by shutdown")

    try:
        from app.utils.drag_pasteboard_helper import get_supervisor as _drag_sup
        _drag_sup().stop()
    except Exception as e:  # noqa: BLE001
        logger.debug(f"native drag helper stop: {e}")

    # Persist delegate orchestration state so plans survive restart
    try:
        from app.agents.delegate_manager import get_delegate_manager
        project_id = ziya_env("ZIYA_PROJECT_ID")
        if project_id:
            mgr = get_delegate_manager(project_id)
            for plan_id in list(mgr._plans.keys()):
                mgr._persist_plan(plan_id)
            active_count = sum(1 for s in mgr._running.values() for _ in s)
            logger.info(f"💾 Persisted {len(mgr._plans)} plan(s), {active_count} running delegate(s)")
    except (ImportError, OSError, RuntimeError, KeyError) as e:
        logger.warning(f"Delegate state persistence during shutdown: {e}")

    # Cancel any ongoing folder scans
    try:
        from app.utils.directory_util import cancel_scan
        cancel_scan()
        logger.debug("Cancelled any ongoing folder scans during shutdown")
    except (OSError, asyncio.CancelledError, RuntimeError) as e:
        logger.warning(f"Error cancelling folder scan: {e}")

    try:
        from app.agents.chat_turn_relay import shutdown_all as _shutdown_chat_turns
        await asyncio.wait_for(_shutdown_chat_turns(), timeout=5.0)
    except Exception as e:  # noqa: BLE001 — shutdown must not be blocked by a stuck turn
        logger.warning(f"Chat turn relay shutdown: {e}")
    
    # MCP shutdown
    if ziya_env("ZIYA_ENABLE_MCP"):
        try:
            # Shut down headless diagram renderer if running
            from app.services.diagram_renderer import shutdown_diagram_renderer
            await shutdown_diagram_renderer()
        except Exception as e:  # noqa: BLE001 — must not skip the MCP shutdown below
            # Playwright raises its own Error (an Exception subclass) when the
            # driver has already died, e.g. after Ctrl-C reached it first.
            logger.debug(f"Diagram renderer shutdown: {e}")

        try:
            from app.mcp.manager import get_mcp_manager
            mcp_manager = get_mcp_manager()
            # Bounded: shutdown() waits on the manager lock (held by any stuck
            # connect) and on each remote session close, none of which has its
            # own timeout.  Unbounded, it keeps uvicorn's serve() from returning,
            # so neither the update restart nor Ctrl-C ever completes.
            await asyncio.wait_for(mcp_manager.shutdown(), timeout=15.0)
            logger.info("MCP manager shutdown completed")
        except asyncio.TimeoutError:
            logger.warning("MCP shutdown did not finish within 15 s; continuing shutdown without it")
        except (OSError, RuntimeError, asyncio.TimeoutError) as e:
            logger.warning(f"MCP shutdown failed: {str(e)}")

async def _initialize_memory_background():
    """Background initialization of the memory system.

    Runs after server startup to handle:
    1. Embedding backfill — embed any memories that lack vectors
    2. Auto-organize — if memories exist but no mind-map, bootstrap structure

    Non-blocking, non-fatal.  If Bedrock is unavailable or the memory
    store is empty, silently returns.
    """
    await asyncio.sleep(2.0)
    # A BaseException: without naming it below, an outage at startup killed
    # this task and skipped the phases after the one that hit it.
    from app.utils.infra_errors import ServiceInfraError

    try:
        from app.mcp.builtin_tools import is_builtin_category_enabled
        if not is_builtin_category_enabled("memory"):
            return
    except (ImportError, RuntimeError):
        return

    try:
        from app.storage.memory import get_memory_storage
        store = get_memory_storage()
        memories = store.list_memories(status="active")
        if not memories:
            return

        # Phase 1: Embedding backfill
        try:
            from app.services.embedding_service import (
                get_embedding_provider, get_embedding_cache,
                backfill_embeddings, NoopProvider,
            )
            # First call in the process probes Bedrock; keep it off the loop.
            provider = await asyncio.to_thread(get_embedding_provider)
            if not isinstance(provider, NoopProvider):
                cache = get_embedding_cache()
                all_ids = [m.id for m in memories]
                missing = cache.missing_ids(all_ids)
                if missing:
                    logger.info(
                        f"🧠 Memory startup: {len(missing)}/{len(memories)} "
                        f"memories need embedding backfill"
                    )
                    to_embed = [(m.id, m.content) for m in memories if m.id in set(missing)]
                    count = await backfill_embeddings(to_embed)
                    logger.info(f"🧠 Memory startup: embedded {count} memories")
                else:
                    logger.debug(f"🧠 Memory startup: all {len(memories)} memories have embeddings")

                # Open proposals are embedded only at add() time, so any
                # proposal created while the provider was unavailable has
                # no vector -- and is invisible to corroboration, the
                # contradiction arbiter and redundancy archival, all of
                # which look proposals up by prop_* id in this cache.
                try:
                    from app.storage.proposals import get_proposals_store
                    opens = get_proposals_store().list_open()
                    open_missing = set(cache.missing_ids([p["id"] for p in opens]))
                    if open_missing:
                        logger.info(
                            f"🧠 Memory startup: {len(open_missing)}/{len(opens)} "
                            f"open proposals need embedding backfill"
                        )
                        n = await backfill_embeddings(
                            [(p["id"], p["content"]) for p in opens if p["id"] in open_missing])
                        logger.info(f"🧠 Memory startup: embedded {n} proposals")
                except Exception as pe:
                    logger.debug(f"🧠 Memory startup: proposal backfill skipped: {pe}")
        except (Exception, ServiceInfraError) as e:
            logger.warning(f"🧠 Memory startup: embedding backfill skipped: {e}")

        # Phase 2: Auto-organize if no mind-map exists
        try:
            nodes = store.list_mindmap_nodes()
            if not nodes and len(memories) >= 10:
                logger.info(
                    f"🧠 Memory startup: {len(memories)} memories with no mind-map — "
                    f"triggering background organization"
                )
                from app.memory import reorganize
                result = await reorganize(store)
                bootstrap = result.get("bootstrap", {})
                logger.info(
                    f"🧠 Memory startup: organized into "
                    f"{bootstrap.get('domains_created', 0)} domains, "
                    f"{bootstrap.get('memories_placed', 0)} memories placed"
                )
        except (Exception, ServiceInfraError) as e:
            logger.warning(f"🧠 Memory startup: auto-organize failed (non-fatal): {e}")

    except Exception as e:
        logger.debug(f"🧠 Memory startup: initialization skipped: {e}")


async def _initialize_mcp_background():
    """Initialize MCP in the background without blocking server startup."""
    global _mcp_ready, _folder_ready, _background_tasks_lock
    _mcp_ready = False
    
    # Small delay to let the server finish starting
    await asyncio.sleep(0.1)
    
    try:
        logger.debug("🔧 Starting background MCP initialization...")
        
        from app.mcp.signing import get_session_secret
        get_session_secret()
        
        from app.mcp.manager import get_mcp_manager
        mcp_manager = get_mcp_manager()
        await mcp_manager.initialize()
        
        if mcp_manager.is_initialized:
            status = mcp_manager.get_server_status()
            connected_servers = sum(1 for s in status.values() if s["connected"])
            total_tools = sum(s["tools"] for s in status.values())
            
            from app.mcp.connection_pool import get_connection_pool as get_secure_pool
            secure_pool = get_secure_pool()
            secure_pool.set_server_configs(mcp_manager.server_configs)

            _mcp_ready = True
            logger.info(f"🔧 MCP ready: {connected_servers} servers, {total_tools} tools")
            _check_and_print_completion_banner()
        else:
            logger.warning("MCP initialization failed or no servers configured")
    except (ImportError, OSError, RuntimeError, asyncio.TimeoutError) as e:
        logger.warning(f"Background MCP initialization failed: {str(e)}")
        _mcp_ready = True
        _check_and_print_completion_banner()

    except (OSError, RuntimeError, ImportError) as e:
        logger.warning(f"Background folder cache warming failed: {e}")
        _folder_ready = True  # Mark as complete even on failure
        _check_and_print_completion_banner()

async def _monitor_key_rotation():
    """Background task that checks for DEK rotation on a schedule."""
    # Wait for startup to complete
    await asyncio.sleep(5)

    while True:
        try:
            from app.utils.encryption import get_encryptor
            encryptor = get_encryptor()

            if encryptor.is_enabled():
                # The encryptor checks rotation needs during _initialize(),
                # but we also check periodically for long-running servers.
                if (encryptor._policy and encryptor._policy.dek_rotation_interval
                        and encryptor._keyring):
                    active = encryptor._keyring.get_active_dek()
                    if active:
                        import time as _time
                        age = _time.time() - active.created_at
                        max_age = encryptor._policy.dek_rotation_interval.total_seconds()
                        if age > max_age:
                            logger.info(f"🔑 KEY_ROTATION: DEK expired (age: {age/86400:.1f}d, max: {max_age/86400:.1f}d), rotating")
                            encryptor._generate_dek()
                            logger.info("🔑 KEY_ROTATION: DEK rotation completed")
        except (OSError, RuntimeError, ValueError) as e:
            logger.debug(f"Key rotation check failed (non-fatal): {e}")

        # Check every hour
        await asyncio.sleep(3600)

async def _periodic_memory_cleanup():
    """Background task that periodically cleans up stale in-memory state.

    Runs every 30 minutes and sweeps:
    - DelegateManager: evicts terminal plans not accessed for 2+ hours
    - PromptCache: forces expired-entry cleanup
    - ThreadStateManager: prunes dead thread entries
    """
    await asyncio.sleep(60)  # Let startup complete

    while True:
        try:
            # Sweep stale delegate plans
            try:
                from app.agents.delegate_manager import _instances as dm_instances
                for mgr in dm_instances.values():
                    mgr.evict_stale_plans(max_age_seconds=7200)
            except (ImportError, RuntimeError) as e:
                logger.debug(f"Delegate plan cleanup skipped: {e}")

            # Retained tool text expires from creation, not last access.
            # Disk/decryption work must not hold the event loop, and it runs
            # on the store's pool, not on a worker every to_thread shares.
            try:
                from app.utils.tool_result_store import cleanup as cleanup_tool_results, run_on_store_pool
                await run_on_store_pool(cleanup_tool_results)
            except Exception:
                logger.warning("Retained-result sweep failed", exc_info=True)

            # Force prompt cache cleanup
            try:
                from app.utils.prompt_cache import get_prompt_cache
                cache = get_prompt_cache()
                cache._cleanup_expired()
            except (ImportError, RuntimeError) as e:
                logger.debug(f"Prompt cache cleanup skipped: {e}")

        except Exception as e:
            logger.debug(f"Periodic cleanup error (non-fatal): {e}")

        await asyncio.sleep(1800)  # Every 30 minutes

# Global state for tracking background task completion
_mcp_ready = True  # Default to true if MCP is disabled
_folder_ready = False
# "mcp_init": the background MCP startup task; "shutting_down": set when the
# lifespan begins its shutdown, after which no completion banner is printed.
_startup_state: dict = {}
_background_tasks_lock = threading.Lock()
_completion_banner_shown = False

def _check_and_print_completion_banner():
    """Print completion banner when all background tasks are done."""
    global _mcp_ready, _folder_ready, _completion_banner_shown, _background_tasks_lock
    
    with _background_tasks_lock:
        # Check if we should print the banner
        mcp_enabled = ziya_env("ZIYA_ENABLE_MCP")
        mcp_done = _mcp_ready or not mcp_enabled
        
        if (mcp_done and _folder_ready and not _completion_banner_shown
                and not _startup_state.get("shutting_down")):
            _completion_banner_shown = True
            # Print prominent completion banner
            print("\n" + "=" * 80)
            print("✅ INITIALIZATION COMPLETE - All systems ready")
            # Optional features a fresh install lacks, and the one command that
            # adds them.  Printed here, not buried in per-tool log lines, because
            # a new user's first diagram request is where the gaps surface.
            try:
                from app.utils.optional_features import missing_feature_lines
                _missing = missing_feature_lines()
            except Exception:  # noqa: BLE001 -- a banner must never block startup
                _missing = []
            if _missing:
                print("ℹ️  Optional features not installed:")
                for _line in _missing:
                    print(_line)
            print("=" * 80 + "\n")

app = FastAPI(
    title="Ziya API",
    description="API for Ziya, an AI workbench powered by LLMs",
    version="0.1.0",
    lifespan=lifespan,
)

# Suppress noisy access logs for high-frequency polling endpoints.
# Rule set lives in app/utils/access_log_filter.py so tests exercise the
# real filter; the private copy that used to live here had drifted and
# missed the per-conversation shadow/consent polls.
import logging as _logging
from app.utils.access_log_filter import install as _install_access_log_filter

_install_access_log_filter()

class _WebSocketLifecycleFilter(_logging.Filter):
    """Filter noisy WebSocket connection open/close messages from uvicorn."""
    _noise = {'connection open', 'connection closed'}
    def filter(self, record: _logging.LogRecord) -> bool:
        msg = record.getMessage()
        if msg.strip() in self._noise:
            return False
        if '/ws/' in msg and ('[accepted]' in msg or '[disconnected]' in msg):
            return False
        return True

_logging.getLogger("uvicorn.error").addFilter(_WebSocketLifecycleFilter())

# Suppress noisy urllib3 connection pool warnings (expected under delegate concurrency)
_logging.getLogger("urllib3.connectionpool").setLevel(_logging.ERROR)

@app.websocket("/ws/feedback/{conversation_id}")
async def feedback_websocket(websocket: WebSocket, conversation_id: str):
    # WebSocket upgrades bypass OriginGuardMiddleware entirely (it only
    # runs on the http ASGI scope) — check explicitly before accept()
    # [PenPal #157, CWE-94].
    if not is_websocket_origin_allowed(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    logger.debug(f"🔄 FEEDBACK: WebSocket connected for conversation {conversation_id}")
    
    # Register this connection
    conn_entry = {
        'websocket': websocket,
        'connected_at': time.time(),
    }
    if conversation_id not in active_feedback_connections:
        active_feedback_connections[conversation_id] = []
    active_feedback_connections[conversation_id].append(conn_entry)
    
    try:
        while True:
            try:
                # Listen for feedback messages
                data = await websocket.receive_json()
                feedback_type = data.get('type')
                
                if feedback_type == 'tool_feedback':
                    logger.info(f"🔄 FEEDBACK: Received tool feedback for {conversation_id}: {data.get('message', '')}")
                    
                    # Shared per-conversation queue — the executor's single
                    # consumer point.  Survives socket reconnects.
                    _enqueue_feedback(conversation_id, data)
                elif feedback_type == 'interrupt':
                    logger.info(f"🔄 FEEDBACK: Received interrupt request for {conversation_id}")
                    _enqueue_feedback(conversation_id, {'type': 'interrupt'})
                
            except WebSocketDisconnect:
                logger.debug(f"🔄 FEEDBACK: WebSocket disconnected for {conversation_id}")
                break
    except WebSocketDisconnect:
        # Client disconnected before entering the receive loop (page reload race)
        logger.debug(f"🔄 FEEDBACK: Client disconnected early for {conversation_id}")
    finally:
        # Clean up connection
        if conversation_id in active_feedback_connections:
            active_feedback_connections[conversation_id] = [
                c for c in active_feedback_connections[conversation_id]
                if c['websocket'] is not websocket
            ]
            # Remove the key entirely if no connections remain
            if not active_feedback_connections[conversation_id]:
                del active_feedback_connections[conversation_id]
        # Drop the shared queue once no connections remain AND nothing is
        # pending.  A non-empty queue is deliberately kept so feedback sent
        # just before a page reload survives for the executor to drain; the
        # executor re-fetches via get_feedback_queue() on every poll, so a
        # later reconnect creating a fresh queue is picked up automatically.
        if not active_feedback_connections.get(conversation_id):
            _q = feedback_queues.get(conversation_id)
            if _q is not None and _q.empty():
                del feedback_queues[conversation_id]

# Create the FastAPI app
@app.websocket("/ws/file-tree")
async def file_tree_websocket(websocket: WebSocket):
    """WebSocket endpoint for real-time file tree update notifications."""
    logger.debug("🔄 FILE_TREE: WebSocket connection attempt")
    if not is_websocket_origin_allowed(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    active_file_tree_connections.add(websocket)
    logger.debug("🔄 FILE_TREE: WebSocket connected")
    
    try:
        # Send initial connection confirmation
        await websocket.send_json({
            'type': 'connected',
            'message': 'File tree watcher connected'
        })
        
        # Keep connection alive - just listen for pings/close
        while True:
            try:
                # Wait for any message (pings, etc.)
                await websocket.receive_text()
            except WebSocketDisconnect:
                logger.debug("🔄 FILE_TREE: WebSocket disconnected")
                break
    except WebSocketDisconnect:
        # Client disconnected before or during the initial send — this is
        # normal during page reloads and browser navigation.
        logger.debug("🔄 FILE_TREE: Client disconnected early (race during page load)")
    finally:
        # Clean up connection
        active_file_tree_connections.discard(websocket)
        logger.debug(f"🔄 FILE_TREE: Connection removed, {len(active_file_tree_connections)} remaining")

@app.websocket("/ws/delegate-stream/{conversation_id}")
async def delegate_stream_websocket(websocket: WebSocket, conversation_id: str):
    """WebSocket endpoint for live delegate conversation streaming.

    When a user views a delegate conversation, the frontend connects here.
    DelegateManager pushes chunks via delegate_stream_relay.push(), which
    this endpoint relays to the connected client in real time.
    """
    if not is_websocket_origin_allowed(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    logger.debug(f"📡 DELEGATE_STREAM: WebSocket connected for {conversation_id[:8]}")

    from app.agents.delegate_stream_relay import connect, disconnect
    await connect(conversation_id, websocket)

    try:
        # Keep alive — wait for client disconnect
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        logger.debug(f"📡 DELEGATE_STREAM: WebSocket disconnected for {conversation_id[:8]}")
    except Exception:  # Intentionally broad: WebSocket protocol errors vary by client
        # Connection errors (e.g. client vanished without close frame) are expected
        logger.debug(f"📡 DELEGATE_STREAM: Connection lost for {conversation_id[:8]}")
    finally:
        await disconnect(conversation_id, websocket)

@app.websocket("/ws/task-runs/{run_id}")
async def task_run_stream_websocket(websocket: WebSocket, run_id: str):
    """WebSocket endpoint for live task-run event streaming.

    Clients receive block_started / iteration_started / iteration_completed
    / block_completed events pushed by the block executor.  Events are
    transient; GET /task-runs/{run_id} is the source of truth for
    reconnecting clients.  See design/task-cards.md §Live observation.
    """
    if not is_websocket_origin_allowed(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    logger.debug(f"📡 TASK_RUN: WebSocket connected for {run_id[:8]}")

    from app.agents.task_run_stream_relay import connect, disconnect
    # Locate the run's on-disk event journal so a server that did not
    # launch this run can tail the executor's events instead of sitting
    # silent.  Optional: an old client that omits project_id still gets
    # this process's in-memory history.
    journal = None
    alive = None
    project_id = websocket.query_params.get("project_id")
    if project_id:
        try:
            from app.storage.projects import ProjectStorage
            from app.storage.task_runs import TaskRunStorage
            from app.utils.paths import get_ziya_home, get_project_dir
            if ProjectStorage(get_ziya_home()).get(project_id):
                _rs = TaskRunStorage(get_project_dir(project_id))
                journal = _rs.journal_path(run_id)
                alive = lambda: _rs.executor_alive(run_id)  # noqa: E731
        except Exception as e:  # noqa: BLE001 — fall back to in-memory only
            logger.debug(f"📡 TASK_RUN: journal lookup failed for {run_id[:8]}: {e}")
    await connect(run_id, websocket, journal=journal, alive=alive)

    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        logger.debug(f"📡 TASK_RUN: WebSocket disconnected for {run_id[:8]}")
    except Exception:  # noqa: BLE001 — intentional broad catch for WS protocol errors
        logger.debug(f"📡 TASK_RUN: Connection lost for {run_id[:8]}")
    finally:
        await disconnect(run_id, websocket)


# PRIORITY ROUTE: /api/chat - MUST BE FIRST TO TAKE PRECEDENCE

@app.post('/api/chat')
async def chat_endpoint(request: Request):
    """Handle chat requests from the frontend with model-specific routing."""
    logger.debug("🔍 CHAT_ENDPOINT: /api/chat endpoint called - PRIORITY ROUTE")
    
    try:
        body = await request.json()
        logger.debug(f"🔍 CHAT_ENDPOINT: Request body keys: {list(body.keys())}")
        
        # Extract data from the request
        messages = body.get('messages', [])
        question = body.get('question', '') or body.get('message', '')  # Check both question and message
        files = body.get('files', [])
        conversation_id = body.get('conversation_id')
        system_prompt_addition = body.get('systemPromptAddition', '')
        project_root = body.get('project_root')
        logger.info(f"🔍 CHAT_ENDPOINT: project_root from request = '{project_root}', body keys = {list(body.keys())}")
        
        # Log if we received any messages with images
        messages_with_images = sum(1 for msg in messages if isinstance(msg, (list, tuple)) and len(msg) >= 3)
        if messages_with_images > 0:
            logger.info(f"🖼️ CHAT_ENDPOINT: Received {messages_with_images} messages with images")
        
        logger.debug(f"🔍 CHAT_ENDPOINT: question='{question[:50]}...', messages={len(messages)}, files={len(files)}")
        
        # Per-conversation / per-project model pin — resolved by the
        # frontend (conversation pin → project pin → none) and sent
        # per-request as modelSelection.  Validated against the same gates
        # /api/set-model enforces; never mutates global model state.
        model_selection = body.get('modelSelection') or {}
        pinned_model = model_selection.get('model') if isinstance(model_selection, dict) else None
        _endpoint = ziya_env("ZIYA_ENDPOINT")
        _pin_endpoint = None
        if pinned_model:
            from app.utils.model_override import validate_model_override
            _pin_err = validate_model_override(pinned_model, _endpoint)
            if _pin_err:
                logger.warning(f"🎯 MODEL_PIN: rejected pin '{pinned_model}': {_pin_err}")
                return JSONResponse({"error": _pin_err, "error_type": "model_pin"}, status_code=400)
            # A pin may name a model on another provider; the executor takes
            # an endpoint_override, so resolve it here and carry it through
            # rather than assuming the running endpoint.
            from app.utils.model_override import resolve_override_endpoint
            _pin_endpoint = resolve_override_endpoint(pinned_model)
            logger.info(
                f"🎯 MODEL_PIN: request pinned to '{pinned_model}'"
                + (f" on endpoint '{_pin_endpoint}'" if _pin_endpoint != _endpoint else "")
            )

        # Check current model to determine routing.  The pin, when present,
        # is the model that will actually stream.
        current_model = pinned_model or ModelManager.get_model_alias()
        # Routability must be judged on the endpoint that will actually run.
        _route_endpoint = _pin_endpoint or _endpoint
        logger.debug(f"🔍 CHAT_ENDPOINT: current_model={current_model}")
        # Routability is owned by the provider factory — the single source of
        # truth for which endpoints can be streamed. Do NOT re-derive a local
        # predicate list here; that duplication is what silently dropped new
        # endpoints (fable5/mythos5, zai, openrouter). A model streams iff the
        # factory can build a provider for its endpoint.
        model_cfg = ModelManager.get_model_config(_route_endpoint, current_model) if current_model else {}
        from app.providers.factory import is_endpoint_supported
        use_direct_streaming = is_endpoint_supported(_route_endpoint, model_cfg)
        logger.debug(
            f"🔍 CHAT_ENDPOINT: model={current_model}, endpoint={_route_endpoint}, "
            f"streamable={use_direct_streaming}")
        
        if use_direct_streaming:
            # Use direct streaming for Bedrock Claude and Nova models
            logger.debug("🔍 CHAT_ENDPOINT: Using DIRECT STREAMING for Bedrock models")
            
            # Format chat history - handle both tuple and dict formats
            chat_history = []
            
            # Check if the question is already the last message to avoid duplication
            messages_to_process = messages
            if messages and question:
                last_msg = messages[-1]
                has_images = False
                
                if isinstance(last_msg, list) and len(last_msg) >= 2:
                    last_content = last_msg[1]
                    # Check if this is a 3-element tuple with images
                    has_images = len(last_msg) >= 3 and last_msg[2]
                elif isinstance(last_msg, dict):
                    last_content = last_msg.get('content', '')
                    has_images = bool(last_msg.get('images'))
                else:
                    last_content = ''
                    has_images = False
                
                # If the last message content matches the question, exclude it
                # UNLESS it has images - then keep it because question doesn't have image data
                if last_content.strip() == question.strip() and not has_images:
                    messages_to_process = messages[:-1]
                    logger.debug(f"Excluded duplicate last message (no images)")
                elif has_images:
                    logger.info(f"🖼️ Keeping last message despite matching question - has images")
            
            # A project-move / global-toggle note is a system entry, which the
            # role filter below drops; fold its text into the turn beside it.
            from app.utils.project_change_note import fold_project_change_notes
            messages_to_process = fold_project_change_notes(messages_to_process)
            # A post from another conversation has role 'peer', which the
            # filter also drops; it becomes human-role text.
            from app.utils.chat_post import fold_peer_posts
            messages_to_process = fold_peer_posts(messages_to_process)

            for msg in messages_to_process:
                if isinstance(msg, list) and len(msg) >= 2:
                    # Frontend tuple format: ["human", "content"]
                    # or ["human", "content", json_encoded_images, timestamp_ms].
                    # The images slot is "" when absent; the timestamp slot
                    # (epoch ms as a string) is hidden from users but exposed
                    # to the model so it can reason about elapsed time.
                    role, content = msg[0], msg[1]
                    images = None
                    if len(msg) >= 3 and msg[2]:
                        try:
                            images = json.loads(msg[2])
                        except (json.JSONDecodeError, TypeError):
                            logger.warning(f"Failed to parse images from message: {msg[2][:100] if len(msg[2]) > 100 else msg[2]}")
                    msg_ts = None
                    if len(msg) >= 4 and msg[3]:
                        try:
                            msg_ts = int(msg[3])
                        except (ValueError, TypeError):
                            msg_ts = None
                    if role in ['human', 'user']:
                        chat_history.append({'type': 'human', 'content': content, 'images': images,
                                             '_timestamp': msg_ts})
                    elif role in ['assistant', 'ai']:
                        chat_history.append({'type': 'ai', 'content': content, 'images': images,
                                             '_timestamp': msg_ts})
                elif isinstance(msg, dict):
                    # Already in dict format
                    role = msg.get('role', msg.get('type', 'user'))
                    content = msg.get('content', '')
                    images = msg.get('images')
                    msg_ts = msg.get('_timestamp') or msg.get('timestamp')
                    if role and content:
                        if role in ['human', 'user']:
                            chat_history.append({'type': 'human', 'content': content, 'images': images,
                                                 '_timestamp': msg_ts})
                        elif role in ['assistant', 'ai']:
                            chat_history.append({'type': 'ai', 'content': content, 'images': images,
                                                 '_timestamp': msg_ts})
            
            logger.info(f"🔍 CHAT_ENDPOINT: Built chat_history with {len(chat_history)} entries")

            # Format the data for stream_chunks - LangChain expects files at top level
            from app.utils import background_turn
            formatted_body = {
                'question': question,
                'conversation_id': conversation_id,
                'chat_history': chat_history,
                'files': files,  # LangChain expects files at top level
                'config': {
                    'conversation_id': conversation_id,
                    'files': files,
                    'systemPromptAddition': system_prompt_addition,
                    'project_root': project_root,
                    'modelOverrides': body.get('modelOverrides', {}),
                    'preferredToolIds': body.get('preferredToolIds', []),
                    'modelSelection': model_selection,
                    # Rigor / evidence / posture / output, resolved by the
                    # client per selector (design/research-modes.md).
                    'researchMode': body.get('researchMode') or {},
                    # The mode the last answer ran at (its turnMode stamp), so
                    # the prompt can say what a change of mode ended.
                    'previousTurnMode': body.get('previousTurnMode'),
                    # What the sending window's file tree has checked for
                    # this conversation (app/utils/conversation_selection.py).
                    'selection': body.get('selection'),
                    # A background turn (the handoff drawer's draft request)
                    # runs beside the conversation's own turn: no diff-apply
                    # hold, and stream_chunks is told (app/utils/background_turn.py).
                    **background_turn.config_for(body),
                }
            }
            
            logger.info("[CHAT_ENDPOINT] Using StreamingToolExecutor via stream_chunks for unified execution")
            
            # The turn runs as a server-owned task (app.agents.chat_turn_relay)
            # and THIS response is merely its first subscriber.  A dropped
            # socket (tab reload, window close) therefore no longer kills the
            # turn; a reconnect via GET /api/chat/turn/{id}/stream replays
            # what was missed.  Explicit Stop arrives at /api/abort-stream.
            # See design/consent-runtime.md §Chat turn relay.
            _turn_headers = {
                "X-Ziya-Model": str(current_model or ""),
                "X-Ziya-Model-Source": "pin" if pinned_model else "global",
            }
            if background_turn.is_background(body):
                # Not a relay turn: start_turn allows one turn per
                # conversation and would cancel the one already running
                # (typically held waiting for its diffs to be applied).
                _body_stream = background_turn.stream(
                    stream_chunks(formatted_body), conversation_id)
            elif conversation_id:
                from app.agents import chat_turn_relay
                await chat_turn_relay.start_turn(
                    conversation_id, stream_chunks(formatted_body), headers=_turn_headers)
                _body_stream = chat_turn_relay.subscribe(conversation_id)
            else:
                # No conversation to reattach to (one-shot callers): the
                # legacy response-owned stream is the correct lifetime.
                _body_stream = stream_chunks(formatted_body)

            return StreamingResponse(
                _keepalive_wrapper(_body_stream),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                    "X-Content-Type-Options": "nosniff",
                    "Transfer-Encoding": "chunked",
                    "X-Nginx-Buffering": "no",
                    "Proxy-Buffering": "off",
                    # Authoritative per-response model report: the model that
                    # actually streams this response, and whether it came from
                    # a per-request pin or the server-global default.  The
                    # frontend sync service uses a 'global'-sourced value to
                    # detect drift caused by /api/set-model from another
                    # session (modelSyncService.reportStreamModel).
                    **_turn_headers,
                    # CORS is owned by CORSMiddleware's loopback
                    # allow_origin_regex; a wildcard here overrode it and made
                    # the AI response cross-origin readable (ASR DP-02).
                }
            )
        else:
            # No routing predicate matched this model. Without this branch the
            # handler would fall through and return None, which FastAPI
            # serializes as a silent 200 "null" — invisible to logs and broken
            # for the frontend. Fail loudly instead.
            logger.error(
                f"chat_endpoint: no streaming route matched model "
                f"'{current_model}' (endpoint={ziya_env('ZIYA_ENDPOINT')}, "
                f"family={model_cfg.get('family')}); returning explicit error")
            return JSONResponse(
                {"error": f"No streaming handler for model '{current_model}'"},
                status_code=500)
    except Exception as e:  # Intentionally broad: top-level HTTP error handler
        # Ensures clients always get a JSON error response, never a bare 500
        logger.error(f"Error in chat_endpoint: {str(e)}")
        return JSONResponse({"error": sanitize_client_error(e)}, status_code=500)


_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
    "X-Content-Type-Options": "nosniff",
    "Transfer-Encoding": "chunked",
    "X-Nginx-Buffering": "no",
    "Proxy-Buffering": "off",
}


@app.get('/api/chat/turn/{conversation_id}')
async def chat_turn_status(conversation_id: str):
    """Is there a turn (running, held, or recently finished) to reattach to?

    200 with ``turn_id: null`` when the relay knows nothing about the
    conversation.  That is the normal answer on every conversation switch --
    the reattach watcher asks for each conversation it opens -- not a
    failure, and the 404 it used to be made Chrome log an error plus a
    failed-fetch trace per switch.  The stream endpoint below keeps its 404:
    reattaching to a turn that does not exist IS an error.  A finished
    turn is reported for the retention window so a tab that reloaded
    mid-turn and came back after completion can still recover the answer
    — the frontend persists assistant messages only from a live stream, so
    the relay is the only place that text still exists.
    """
    from app.agents import chat_turn_relay
    st = await chat_turn_relay.status_async(conversation_id)
    if st is None:
        return JSONResponse({"conversation_id": conversation_id, "turn_id": None})
    return JSONResponse(st)


@app.get('/api/chat/turns')
async def chat_turns_list():
    """Every turn the relay holds (running, held, or retained after finishing).

    A reloaded tab reads this once so it can resubscribe to turns in
    conversations it is NOT showing.  Without it only the viewed
    conversation was reattached, and a turn running elsewhere (e.g. parked
    in a job_wait) had no subscriber, hit the disconnect grace timer and
    was cancelled.
    """
    from app.agents import chat_turn_relay
    return JSONResponse({"turns": await chat_turn_relay.all_statuses_async()})


@app.get('/api/chat/turns/active')
async def chat_turns_active():
    """Turns running in this process right now.

    In memory only, so browsers can poll it: it is how they find turns the
    server started (a post from another conversation, a spawned child) and
    attach to them.
    """
    from app.agents import chat_turn_relay
    return JSONResponse({"turns": chat_turn_relay.active_statuses()})


@app.post('/api/chat/turns/watch')
async def chat_turns_watch(request: Request):
    """A browser follows these conversations' running server-started turns
    without subscribing to them (body: ``{"conversation_ids": [...]}``).

    Each counts as viewed for a while (chat_turn_relay.note_watched), so
    the turn still waits for Apply and still shows its context card.  The
    browser repeats this on every running-turn poll.
    """
    from app.agents import chat_turn_relay
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 -- a bad body watches nothing
        body = None
    ids = body.get("conversation_ids") if isinstance(body, dict) else None
    return JSONResponse({"watched": chat_turn_relay.note_watched(ids)})


@app.get('/api/chat/turn/{conversation_id}/stream')
async def chat_turn_stream(conversation_id: str):
    """Reattach to a turn: replay of buffered frames, then the live tail.

    Same SSE shape and the same model-attribution headers the original
    /api/chat response carried, so the frontend's existing reader handles
    it unchanged.  A `relay_replay_truncated` frame leads the replay when
    the buffer had to drop its head.  Explicit Stop is /api/abort-stream
    (app/routes/misc_routes.py), which now cancels the relayed turn.
    """
    from app.agents import chat_turn_relay
    turn_headers = await chat_turn_relay.turn_headers_async(conversation_id)
    if turn_headers is None:
        return JSONResponse({"error": "no turn for conversation"}, status_code=404)
    return StreamingResponse(
        _keepalive_wrapper(chat_turn_relay.subscribe(conversation_id)),
        media_type="text/event-stream",
        headers={**_SSE_HEADERS, **turn_headers},
    )


# Infrastructure outages -> 503.  Added FIRST so it is the innermost
# middleware: ServiceInfraError is a BaseException, which no Starlette
# handler or BaseHTTPMiddleware catches (see the module docstring).
from app.utils.infra_error_middleware import InfraErrorMiddleware
app.add_middleware(InfraErrorMiddleware)


# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    # Loopback-only: the bundled UI is same-origin, and a dev server on
    # another localhost port is still permitted by the regex. Credentials
    # are disabled — the API is gated by the local process's AWS creds,
    # not by browser-sent cookies, so credentialed cross-origin access
    # serves no legitimate purpose.
    allow_origin_regex=r"https?://(localhost|127\.0\.0\.1)(:\d+)?",
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type"],
    expose_headers=["X-Ziya-Instance", "X-Ziya-Server-Message-Id"],
)

# Add streaming middleware
app.add_middleware(StreamingMiddleware)

# Add request size middleware
# Local transcription streams its upload to disk and enforces its own, much
# larger ceiling (ZIYA_TRANSCRIBE_MAX_MB) so a 30-minute recording fits.
# Conversation sync gets ZIYA_BULK_SYNC_MAX_MB so a single conversation
# over 20 MB (many images) can still reach the server.
from app.routes.transcription_routes import transcription_request_limit
from app.middleware.request_size import BULK_SYNC_PATH_PATTERN, bulk_sync_request_limit
app.add_middleware(
    RequestSizeMiddleware,
    default_max_size_mb=20,  # 20MB
    path_limits={"/api/transcribe": transcription_request_limit()},
    path_patterns={BULK_SYNC_PATH_PATTERN: bulk_sync_request_limit()},
)

# Add model settings middleware
app.add_middleware(ModelSettingsMiddleware)

# Add error handling middleware
app.add_middleware(ErrorHandlingMiddleware)

# Add hunk status middleware
app.add_middleware(HunkStatusMiddleware)

# Add continuation middleware
app.add_middleware(ContinuationMiddleware)

# Project context middleware — outermost so all handlers see the correct project root.
# Reads X-Project-Root header and sets request-scoped ContextVar.
app.add_middleware(ProjectContextMiddleware)

# Security headers — XSS protection, CSP, clickjacking prevention.
app.add_middleware(SecurityHeadersMiddleware)

# Instance identity — every response carries X-Ziya-Instance so a client can
# tell when the server behind its origin has changed (port reuse, tunnels).
from app.middleware.instance_header import InstanceHeaderMiddleware
app.add_middleware(InstanceHeaderMiddleware)

# Origin guard — reject cross-origin state-changing requests (CSRF /
# browser drive-by protection). Pairs with the loopback CORS policy above.
from app.middleware.origin_guard import OriginGuardMiddleware
app.add_middleware(OriginGuardMiddleware)

# Import and include AST routes
from app.routes.ast_routes import router as ast_router
app.include_router(ast_router)

# Add connection state tracking middleware
@app.middleware("http")
async def connection_state_middleware(request: Request, call_next):
    """Track connection state to handle disconnections gracefully."""
    # Only log API requests, not static assets
    if not request.url.path.startswith('/static/'):
        logger.debug(f"🔍 MIDDLEWARE: Request {request.method} {request.url.path}")
    
    try:
        # Initialize connection state
        request.state.disconnected = False
        
        response = await call_next(request)
        return response
    except Exception as e:  # Intentionally broad: SSE stream must not propagate
        # Connection errors are checked and logged at appropriate severity below
        # Check if this is a connection-related error
        error_str = str(e).lower()
        if any(term in error_str for term in ['connection', 'broken pipe', 'client disconnect']):
            logger.debug(f"Connection error detected: {e}")
            request.state.disconnected = True
        raise

# Host guard, outermost: registered last, so it runs first.  A Host header
# naming another site (DNS rebinding) is refused before anything else runs,
# WebSocket upgrades included (app/utils/host_guard.py).
from app.utils.host_guard import HostGuardMiddleware
app.add_middleware(HostGuardMiddleware)

# Import and include MCP routes
from app.routes.mcp_routes import router as mcp_router
app.include_router(mcp_router)

# Import and include conversation management routes
from app.routes.conversation_routes import router as conversation_router
app.include_router(conversation_router)

# Import and include MCP registry routes
from app.routes.mcp_registry_routes import router as mcp_registry_router
app.include_router(mcp_registry_router)

# Import and include export routes
from app.routes.export_routes import router as export_router
app.include_router(export_router)

# Include session management API routes
app.include_router(projects.router)
app.include_router(contexts.router)
app.include_router(skills.router)
app.include_router(bench_api.router)
app.include_router(agents_api.router)
app.include_router(chats.router)
app.include_router(tokens.router)
app.include_router(delegates_api.router)
app.include_router(memory_api.router)
app.include_router(beads_api.router)
app.include_router(handoff_api.router)
app.include_router(backlog_api.router)
app.include_router(consent_api.router)
app.include_router(context_recovery_api.router)
app.include_router(ledger_api.router)
app.include_router(task_cards.router)
app.include_router(task_runs.router)
app.include_router(task_bindings.router)
app.include_router(jobs_api.router)
app.include_router(drag_helper_api.router)
app.include_router(commands_api.router)
app.include_router(extras_api.router)
app.include_router(schedules_api.router)
app.include_router(schedules_api.status_router)
# Background turn streams over one connection (design/chat-turn-mux.md).
from app.agents.chat_turn_mux import router as chat_turn_mux_router
app.include_router(chat_turn_mux_router)
app_logger.info("Session management API routes loaded")

# Import and include model routes
# Conversation graph visualization
from app.routes.graph_routes import router as graph_router
app.include_router(graph_router)

# Headless diagram rendering (requires optional Playwright dependency)
from app.routes.diagram_routes import router as diagram_router
app.include_router(diagram_router)

# Dataset rows for ziya://dataset/<id> chart data (design/dataset-store.md)
from app.routes.dataset_routes import router as dataset_router
app.include_router(dataset_router)

# Rendered images of a conversation, shown by URL (app/utils/image_store.py)
from app.routes.chat_image_routes import router as chat_image_router
app.include_router(chat_image_router)

# Header update chip: newer installed version, restart into it
from app.routes.update_routes import router as update_router
app.include_router(update_router)

# Model configuration routes
from app.routes.model_routes import router as model_router
app.include_router(model_router)

# Phase 3b extracted routes
from app.routes.folder_routes import router as folder_router
app.include_router(folder_router)

from app.routes.token_routes import router as token_router
app.include_router(token_router)

from app.routes.debug_routes import router as debug_router
app.include_router(debug_router)

from app.routes.usage_routes import router as usage_router
app.include_router(usage_router)

from app.routes.shadow_routes import router as shadow_router
app.include_router(shadow_router)

from app.routes.diff_routes import router as diff_router
app.include_router(diff_router)

from app.routes.page_routes import router as page_router
app.include_router(page_router)

from app.routes.transcription_routes import router as transcription_router
app.include_router(transcription_router)

from app.routes.misc_routes import router as misc_router
app.include_router(misc_router)

# Initialize Ziya home directory
@app.on_event("startup")
async def init_ziya_home():
    ziya_home = get_ziya_home()
    app_logger.info(f"Ziya home directory initialized at {ziya_home}")

# Import and include AST routes
# AST routes already imported and included above
initialize_ast_if_enabled()

def get_templates_dir():
    """Get the templates directory."""
    current_dir = os.path.dirname(os.path.abspath(__file__))
    app_templates_dir = os.path.join(current_dir, "templates")
    
    if os.path.exists(app_templates_dir):
        logger.debug(f"Found templates in app package: {app_templates_dir}")
        return app_templates_dir
    
    # Create minimal templates if none exist
    os.makedirs(app_templates_dir, exist_ok=True)
    index_html = os.path.join(app_templates_dir, 'index.html')
    if not os.path.exists(index_html):
        with open(index_html, 'w') as f:
            f.write("""<!DOCTYPE html>
<html><head><title>Ziya</title></head>
<body><h1>Ziya</h1><p>API available at <a href="/docs">/docs</a></p></body>
</html>""")
    
    return app_templates_dir

def _pin_frontend_mime_types(db=mimetypes):
    """Make sure the UI's scripts and styles are served with usable types.

    On Windows, mimetypes is filled from the registry, where ``.js`` is often
    ``text/plain`` (editors and SDKs set it).  The security middleware sends
    ``X-Content-Type-Options: nosniff``, so browsers then refuse to run the
    UI's scripts and the page stays blank.  Correct entries are left alone.
    """
    for ext, wanted, accepted in (
        (".js", "text/javascript", ("text/javascript", "application/javascript")),
        (".mjs", "text/javascript", ("text/javascript", "application/javascript")),
        (".css", "text/css", ("text/css",)),
    ):
        if db.guess_type("x" + ext)[0] not in accepted:
            db.add_type(wanted, ext)


templates_dir = get_templates_dir()
templates = Jinja2Templates(directory=templates_dir)

# Mount static files from templates directory
static_dir = os.path.join(templates_dir, "static")
_pin_frontend_mime_types()
if os.path.exists(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")
    logger.debug(f"Mounted static files from {static_dir}")

async def _keepalive_wrapper(async_gen, interval: float = 15.0):
    """Wrap an async generator with periodic SSE keepalive comments.

    When the inner generator is busy (e.g. tool execution), the SSE
    connection can go idle for minutes. Browsers and proxies may treat
    an idle connection as dead and drop it — especially when the tab is
    backgrounded (screen saver, lid close, etc.).

    SSE spec allows lines starting with ':' as comments that clients
    silently ignore, so we periodically inject ': keepalive\\n\\n' to
    keep the TCP connection alive.
    """

    # ONE task drives the whole generator.  The earlier shape created a new
    # task per frame (``ensure_future(gen.__anext__())``), and a task runs in
    # a copy of the creator's context: a ContextVar set inside the generator
    # (``set_conversation_id`` / ``set_project_root`` at the top of
    # stream_chunks, before its first yield) was gone by the second frame.
    # Every tool that resolves the record from app.context -- handoff_write
    # first of all -- then failed with "no conversation_id is set".  Turns
    # through chat_turn_relay were immune (``_pump`` is one task); the
    # background turn (app/utils/background_turn.py) and the one-shot path
    # come through here and were not.  The queue holds one frame, so the
    # generator is never run ahead of the client.
    queue: asyncio.Queue = asyncio.Queue(maxsize=1)

    async def _pump(gen=async_gen):
        try:
            async for item in gen:
                await queue.put(("item", item))
        except (asyncio.CancelledError, KeyboardInterrupt, SystemExit, GeneratorExit):
            raise
        # BaseException: ServiceInfraError is one by design, and reaching
        # here uncaught ended the response with no error frame.
        except BaseException as exc:  # Intentionally broad: wraps entire SSE stream
            await queue.put(("error", exc))
        else:
            await queue.put(("end", None))

    pump = asyncio.ensure_future(_pump())
    try:
        while True:
            try:
                kind, payload = await asyncio.wait_for(queue.get(), timeout=interval)
            except asyncio.TimeoutError:
                # No data within the interval: keepalive, the pump stays alive.
                yield ": keepalive\n\n"
                continue
            if kind == "item":
                yield payload
            elif kind == "error":
                # Any unhandled error must produce a client-visible error event, not a silent drop
                logger.error(f"_keepalive_wrapper: stream_chunks raised: {payload!r}",
                             exc_info=(type(payload), payload, payload.__traceback__))
                yield f"data: {json.dumps({'error': sanitize_client_error(payload), 'error_type': 'stream_error'})}\n\n"
                yield "data: {\"type\": \"stream_end\"}\n\n"
                break
            else:
                break
    finally:
        # The response is gone (client disconnect, or this generator closed):
        # cancel the pump so the inner generator ends with it.
        if not pump.done():
            pump.cancel()

async def stream_chunks(body):
    """Stream chunks from the agent executor."""
    logger.debug("stream_chunks: called")
    
    # Initialize diff validation hook
    from app.utils.diff_validation_hook import DiffValidationHook
    from app.config.app_config import ENABLE_DIFF_VALIDATION, AUTO_REGENERATE_INVALID_DIFFS, AUTO_ENHANCE_CONTEXT_ON_VALIDATION_FAILURE
    
    files = body.get("config", {}).get("files", [])
    conversation_id = body.get("conversation_id")
    # The file selection belongs to the conversation, not to the window that
    # sent the turn (app/utils/conversation_selection.py).  Resolved before
    # anything reads ``files``, and written back because the body is read
    # again further down.
    from app.utils.conversation_selection import resolve_turn_files
    files = await asyncio.to_thread(resolve_turn_files, conversation_id, files, body)
    body.setdefault("config", {})["files"] = files
    # chat_spawn gives its children the file selection of the turn that
    # spawned them; a server-started turn has no window to take one from.
    from app.utils.chat_spawn import note_turn_files
    # A background turn shares the conversation with a turn that may still be
    # running; it must not touch that turn's feedback, diff-apply state, file
    # selection or server-started mark.
    from app.utils import background_turn
    _background = background_turn.in_config(body)
    # A server-started turn carries no selection and must not replace the
    # one a window last sent.
    if not _background:
        note_turn_files(conversation_id, files, server_started=bool(
            body.get("config", {}).get("server_started")))
    # A new turn starts with a clean feedback slate.  Feedback a dead turn
    # left behind was already recovered by the frontend as its own message
    # (FeedbackRecoveryWatcher); re-injecting it here delivered it twice, and
    # after an edit-and-resubmit delivered text the user had truncated away.
    if conversation_id and not _background:
        _stale_fb = discard_stale_feedback(conversation_id)
        if _stale_fb:
            logger.info(f"🔄 FEEDBACK: discarded {_stale_fb} stale item(s) from a previous turn of {conversation_id}")
    project_root = body.get("config", {}).get("project_root") or body.get("project_root")
    # A selected file the model removed stays out until the window stops
    # sending it; after that, checking it again brings it back.  Not for a
    # server-started turn, which carries no selection.
    if (conversation_id and not _background
            and not body.get("config", {}).get("server_started")):
        from app.utils.chat_context_files import reconcile_context_exclusions
        await asyncio.to_thread(
            reconcile_context_exclusions, conversation_id, files, project_root)
    system_prompt_addition = body.get("config", {}).get("systemPromptAddition", "")
    model_overrides = body.get("config", {}).get("modelOverrides", {})
    preferred_tool_ids = body.get("config", {}).get("preferredToolIds", [])
    # Per-conversation / per-project model pin.  Validated at the /api/chat
    # boundary; re-validated here defensively (stream_chunks has other
    # callers) — an invalid pin is dropped with a warning, not fatal.
    model_selection = body.get("config", {}).get("modelSelection", {}) or {}
    pinned_model = model_selection.get("model") if isinstance(model_selection, dict) else None
    pinned_endpoint = None
    if pinned_model:
        from app.utils.model_override import validate_model_override
        _pin_err = validate_model_override(pinned_model, ziya_env("ZIYA_ENDPOINT"))
        if _pin_err:
            logger.warning(f"🎯 MODEL_PIN: dropping invalid pin in stream_chunks: {_pin_err}")
            pinned_model = None
        else:
            # None when the pin names the running endpoint's own model, which
            # leaves endpoint_override unset and preserves prior behavior.
            from app.utils.model_override import resolve_override_endpoint
            _resolved = resolve_override_endpoint(pinned_model)
            if _resolved and _resolved != ziya_env("ZIYA_ENDPOINT"):
                pinned_endpoint = _resolved

    # Research mode (design/research-modes.md).  None at the default
    # selectors, which every consumer treats as the behaviour before them.
    # A background turn runs beside the conversation's own and takes none.
    from app.utils.research_mode import from_request as research_mode_from_request
    research_mode = (
        None if _background
        else research_mode_from_request(body.get("config", {}).get("researchMode")))
    # The stamp of the answer before this turn: a change of mode is stated
    # on the turn after it (research_mode.transition_notice).
    previous_turn_mode = (
        None if _background else body.get("config", {}).get("previousTurnMode"))
    # Kept for a parent resumed by its children's join (app/utils/spawn_join.py):
    # that turn is server-started and would otherwise read only the saved mode.
    if not _background:
        from app.utils.spawn_join import note_turn_mode
        note_turn_mode(conversation_id, research_mode)
    
    # Use request-scoped context (set by ProjectContextMiddleware) if no explicit body param.
    # Fall back to body param for backwards compatibility with older frontends.
    if not project_root:
        from app.context import get_project_root_or_none
        project_root = get_project_root_or_none()

    validation_hook = DiffValidationHook(
        enabled=ENABLE_DIFF_VALIDATION,
        auto_regenerate=AUTO_REGENERATE_INVALID_DIFFS,
        current_context=files
    )
    accumulated_content = ""
    # References the tools of this turn touched (design/conversation-
    # references.md): derived from tool_display chunks below, the way the ✦
    # skill pickup is, and written to the chat record once after the reply.
    from app.utils.conversation_references import (
        pickup_from_tool_display, record_turn as record_reference_turn, turn_index,
    )
    _ref_pickups = []
    
    # Project root is now handled by ProjectContextMiddleware via X-Project-Root header.
    # Also set the ContextVar from the body param for backwards compatibility.
    if project_root and os.path.isdir(project_root):
        from app.context import set_project_root
        set_project_root(project_root)
        logger.info(f"🔄 PROJECT: Request-scoped project root = {project_root}")
    # A chat turn means this project is in use: index it (in the
    # background, once) if it has not been.  Other projects that merely
    # have a tab open are not indexed -- see ProjectContextMiddleware.
    if project_root and os.path.isdir(project_root):
        from app.middleware.project_context import ensure_ast_indexed
        ensure_ast_indexed(project_root)

    # Restore 0.3.0 direct streaming behavior
    use_direct_streaming = True
    
    # Check if we should use direct streaming
    if use_direct_streaming:
        logger.debug("stream_chunks: using StreamingToolExecutor")

        # Extract data from body for StreamingToolExecutor
        question = body.get("question", "")
        chat_history = body.get("chat_history", [])
        files = body.get("config", {}).get("files", [])
        conversation_id = body.get("conversation_id")
        project_root = body.get("config", {}).get("project_root") or body.get("project_root")

        # Server-side skill assembly (design/capabilities-hub.md, slice 3).
        # Prompt text, modelOverrides and preferredToolIds come from the SAME
        # bench resolution GET /bench returns, so what the hub shows as
        # "always" is what the model receives.  The client's fields stay as
        # the fallback for one release (see bench_prompt.merge_bench_prompt).
        # Off the event loop: prompt_inputs walks the skill roots on disk.
        # On the dedicated turn pool, not asyncio.to_thread: the default
        # executor fills with gitignore/folder scans on the first request
        # after startup and a turn queued there waits for the scan deadline.
        _bench_catalog_names = None
        try:
            from app.utils.bench_prompt import resolve_bench_prompt, merge_bench_prompt
            from app.context import get_project_root_or_none as _gpr
            from app.utils.turn_executor import run_on_turn_executor
            _bench = await run_on_turn_executor(
                resolve_bench_prompt, project_root or _gpr(), conversation_id)
            system_prompt_addition, model_overrides, preferred_tool_ids, _bench_catalog_names = (
                merge_bench_prompt(_bench, system_prompt_addition, model_overrides, preferred_tool_ids))
        except Exception as e:  # noqa: BLE001 -- never fail a turn over skill assembly
            logger.warning(f"Bench prompt assembly failed (using client values): {e}")

        # Set conversation_id in the request-scoped ContextVar so
        # retrieval-feedback hooks (deep in memory_prompt and tools)
        # can record which conversation loaded each memory without
        # threading conversation_id through every call.
        if conversation_id:
            from app.context import set_conversation_id
            set_conversation_id(conversation_id)

        if question:
            # Log the user's question at INFO level for operational visibility
            if question.strip():
                logger.info(f"👤 USER QUERY: {question}")

            # Check for common connectivity-related errors early
            try:
                # Quick connectivity check before expensive operations
                state = ModelManager.get_state()
                if state.get('last_auth_error') and 'i/o timeout' in str(state.get('last_auth_error')):
                    yield f"data: {json.dumps({'error': 'Network connectivity issue detected. Please check your internet connection and try again.', 'error_type': 'connectivity'})}\n\n"
                    return
            except (OSError, RuntimeError, asyncio.TimeoutError) as conn_check_error:
                logger.debug(f"Connectivity pre-check failed: {conn_check_error}")
            
            # Named in the handler below: a BaseException, so ``except
            # Exception`` alone lets an embedding/service-model outage through.
            from app.utils.infra_errors import ServiceInfraError
            try:
                from app.streaming_tool_executor import StreamingToolExecutor
                
                chunk_count = 0
                
                # Get current model state
                state = ModelManager.get_state()
                # _state['aws_region'] is None until the model has been
                # (re)initialized in this process; the key exists, so a
                # .get() default never applies. Passing None into boto3
                # raises NoRegionError for any user without a profile region
                # or AWS_DEFAULT_REGION (botocore does not read AWS_REGION).
                # Fall back to the same resolution the rest of the app uses.
                from app.utils.aws_utils import get_current_region
                current_region = state.get('aws_region') or get_current_region()
                # ModelManager._state['aws_profile'] can legitimately still be
                # None here (it's only set when a profile lookup succeeds at
                # init time, which can race CLI --profile propagation). Fall
                # back to the environment directly so --profile/ZIYA_AWS_PROFILE
                # is never silently dropped by a stale/unset cached state value.
                aws_profile = state.get('aws_profile') or ziya_env("ZIYA_AWS_PROFILE") or os.environ.get("AWS_PROFILE")
                endpoint = ziya_env("ZIYA_ENDPOINT")
                
                logger.debug(f"🔍 DIRECT_STREAMING_DEBUG: About to call build_messages_for_streaming with {len(files)} files")
                # Build messages with full context using the same function as LangChain path - use langchain format like 0.3.0
                logger.debug(f"🔍 CALLING_BUILD_MESSAGES: About to call build_messages_for_streaming")
                # build_messages_for_streaming (via extract_codebase ->
                # read_file_content -> extract_document_text) can run
                # synchronous, CPU-bound document parsing (e.g. pdfplumber on
                # a PDF with a dense/malformed object graph) that takes
                # seconds to minutes. Run it in a worker thread so it cannot
                # block the single-threaded asyncio event loop and starve
                # every other in-flight request on this process.  Uses the
                # turn pool so it is not itself starved by scan work parked
                # on the default executor (see app/utils/turn_executor.py).
                from app.utils.turn_executor import run_on_turn_executor
                messages = await run_on_turn_executor(
                    build_messages_for_streaming, question, chat_history, files,
                    conversation_id, use_langchain_format=True,
                    system_prompt_addition=system_prompt_addition,
                    model_override=pinned_model,
                    skill_catalog_names=_bench_catalog_names,
                    research_mode=research_mode,
                    background=_background,
                    previous_turn_mode=previous_turn_mode,
                )
                logger.debug(f"🔍 DIRECT_STREAMING_PATH: Built {len(messages)} messages with full context")
                
                # Debug the system message content
                if messages and hasattr(messages[0], 'content'):
                    system_content_length = len(messages[0].content)
                    logger.debug(f"🔍 DIRECT_STREAMING_DEBUG: System message length = {system_content_length}")
                    logger.debug(f"🔍 DIRECT_STREAMING_DEBUG: System message preview = {messages[0].content[:200]}...")
                
                # Off the event loop: the first executor for a model builds
                # its Bedrock client (boto3 session, STS identity call).
                executor = await run_on_turn_executor(
                    StreamingToolExecutor,
                    profile_name=aws_profile, region=current_region,
                    model_override=pinned_model,
                    endpoint_override=pinned_endpoint,
                )
                logger.debug(
                    f"🚀 DIRECT_STREAMING: Created StreamingToolExecutor with "
                    f"profile={aws_profile}, region={current_region}, "
                    f"model_override={pinned_model}, "
                    f"endpoint_override={pinned_endpoint}")
                # Read by the turn-end completeness gate
                # (app/utils/research_gate.py).
                executor.research_mode = research_mode
                
                # Apply per-request model overrides from active skills
                if model_overrides:
                    logger.info(f"🎯 SKILL_OVERRIDES: Applying model overrides: {model_overrides}")
                    if 'temperature' in model_overrides:
                        executor.temperature_override = float(model_overrides['temperature'])
                    if 'maxOutputTokens' in model_overrides:
                        executor.max_tokens_override = int(model_overrides['maxOutputTokens'])

                # Send initial heartbeat
                yield f"data: {json.dumps({'heartbeat': True, 'type': 'heartbeat'})}\n\n"
                
                # Get MCP tools — use process-level cache to avoid rebuilding wrappers each request
                global _mcp_tools_cache, _mcp_tools_cache_ts
                if time.time() - _mcp_tools_cache_ts > _MCP_TOOLS_CACHE_TTL:
                    try:
                        from app.mcp.enhanced_tools import create_secure_mcp_tools
                        from app.utils.turn_executor import run_on_turn_executor
                        _mcp_tools_cache = await run_on_turn_executor(
                            create_secure_mcp_tools)
                        _mcp_tools_cache_ts = time.time()
                    except (ImportError, OSError, RuntimeError) as e:
                        logger.warning("Failed to refresh MCP tools cache: %s", e)
                        _mcp_tools_cache = []
                mcp_tools = list(_mcp_tools_cache)
                
                # Filter tools by skill preferences if specified
                if preferred_tool_ids and mcp_tools:
                    preferred_set = set(preferred_tool_ids)
                    # Partition: preferred tools first, then the rest
                    preferred = [t for t in mcp_tools if t.name in preferred_set]
                    others = [t for t in mcp_tools if t.name not in preferred_set]
                    mcp_tools = preferred + others
                    logger.info(f"🎯 SKILL_TOOLS: Prioritized {len(preferred)} tools from active skills, {len(others)} others")

                # hold_for_diff_apply: this surface has Apply buttons, so a
                # response with diffs waits for them (design/await-diff-apply.md).
                # A server-started turn (app/utils/server_turn.py) has nobody
                # at the buttons and turns the hold off in its body.
                async for chunk in executor.stream_with_tools(messages, tools=mcp_tools, conversation_id=conversation_id, project_root=project_root,
                                                              feedback_key=background_turn.feedback_key(conversation_id) if _background else None,
                                                              hold_for_diff_apply=body.get("config", {}).get("hold_for_diff_apply", True)):
                    chunk_count += 1
                    
                    # Centralized REWIND_MARKER stripping: remove from ALL text content
                    # before any downstream processing (diff-fence, accumulator, yield).
                    # Rewind metadata is carried by chunk['rewind'] / chunk['to_marker'],
                    # not by the HTML comment in content.
                    if chunk.get('type') == 'text' and chunk.get('content') and not chunk.get('rewind'):
                        chunk['content'] = re.sub(r'<!-- REWIND_MARKER: [^>]+ -->\n*', '', chunk['content'])

                    # Accumulate text content for validation
                    if chunk.get('type') == 'text':
                        accumulated_content += chunk.get('content', '')
                    
                    # Log all chunks for debugging
                    chunk_type = chunk.get('type', 'unknown')
                    logger.debug(f"🔍 CHUNK_RECEIVED: type={chunk_type}, chunk_count={chunk_count}")
                    
                    # Convert to expected format and yield all chunk types
                    if chunk.get('type') == 'text':
                        content = chunk.get('content', '')
                        # Forward rewind chunks with metadata so frontend can splice properly
                        if chunk.get('rewind') and chunk.get('to_marker'):
                            yield f"data: {json.dumps({'type': 'rewind', 'to_marker': chunk['to_marker'], 'content': content})}\n\n"
                        else:
                            # Strip REWIND_MARKER HTML comments that leaked into content
                            cleaned = re.sub(r'<!-- REWIND_MARKER: [^>]+ -->\n*', '', content)
                            if cleaned != content:
                                logger.warning(f"🔄 REWIND_LEAK: Stripped leaked REWIND_MARKER from content chunk")
                            if cleaned:
                                yield f"data: {json.dumps({'content': cleaned})}\n\n"
                    elif chunk.get('type') == 'tool_start':
                        # Stream tool start notification
                        yield f"data: {json.dumps({'tool_start': chunk})}\n\n"
                    elif chunk.get('type') == 'tool_display':
                        logger.debug(f"🔍 TOOL_DISPLAY: {chunk.get('tool_name')} completed")
                        # Stream tool result
                        yield f"data: {json.dumps({'tool_result': chunk})}\n\n"
                        # ✦ pickup: an on-demand skill loaded this turn
                        # (design/capabilities-hub.md, slice 5).
                        _cap = capability_used_event(chunk)
                        if _cap:
                            yield f"data: {json.dumps(_cap)}\n\n"
                        # 📎 pickup: a URL / file / PDF / thread a tool read.
                        _ref = pickup_from_tool_display(chunk, project_root)
                        if _ref:
                            _ref_pickups.append(_ref)
                    elif chunk.get('type') == 'tool_execution':  # Legacy support
                        logger.debug(f"🔍 TOOL_EXECUTION (legacy): {chunk.get('tool_name')} completed")
                    elif chunk.get('type') == 'stream_end':
                        # A reason (max_iterations, no_activity) means the
                        # turn ended without a closing answer.  Passed on so
                        # the client does not record it as complete.
                        if chunk.get('reason'):
                            yield f"data: {json.dumps({'type': 'stream_end', 'reason': chunk.get('reason')})}\n\n"
                        break
                    elif chunk.get('type') == 'error':
                        logger.info(f"🔐 ERROR_CHUNK: Received error chunk: {chunk}")
                        from app.utils.overflow_collect import relay_fields
                        yield f"data: {json.dumps({'error': chunk.get('content', 'Unknown error'), 'error_type': chunk.get('error', 'unknown'), 'can_retry': chunk.get('can_retry', False), 'retry_message': chunk.get('retry_message', ''), **relay_fields(chunk)})}\n\n"
                    elif chunk.get('type') == 'continuation_rewind':
                        # Keep server-side validation content aligned with the
                        # frontend-visible content before relaying the rewind.
                        # accumulated_content spans every iteration of the
                        # turn; the event's line number does not.
                        from app.utils.continuation_rewind import apply_rewind
                        accumulated_content, _rewound = apply_rewind(accumulated_content, chunk)
                        if not _rewound:
                            logger.warning(
                                "Continuation rewind not applied (rewind_line=%r)",
                                chunk.get('rewind_line'),
                            )
                        yield f"data: {json.dumps(chunk)}\n\n"
                    elif chunk.get('type') == 'continuation_failed':
                        # chatApi marks the response incomplete and disables
                        # Apply for any diff left by a failed continuation.
                        yield f"data: {json.dumps(chunk)}\n\n"
                    elif chunk.get('type') == 'tool_group_end':
                        # Closes a parallel tool group's container in the chat
                        # (app/tool_batch.py -> chatApi appendGroupEnd).  Without
                        # it the group is never closed and the renderer draws the
                        # rest of the message inside it.
                        yield f"data: {json.dumps(chunk)}\n\n"
                    elif chunk.get('type') in ('consent_opened', 'consent_answered', 'context_recovery'):
                        # Consent runtime: the frontend renders a ConsentPanel
                        # at the tool block and answers via /api/consent.
                        # context_recovery: a refused turn held for the
                        # recovery card (app/utils/overflow_hold.py).
                        yield f"data: {json.dumps(chunk)}\n\n"
                    elif chunk.get('type') == 'heartbeat':
                        # Pass through heartbeat messages
                        yield f"data: {json.dumps({'heartbeat': True, 'type': 'heartbeat'})}\n\n"
                    elif chunk.get('type') == 'tool_result_for_model':
                        # Don't stream to frontend - this is for model conversation only
                        logger.debug(f"Tool result for model conversation: {chunk.get('tool_use_id')}")
                    elif chunk.get('type') == 'feedback_delivered':
                        # Confirms mid-stream feedback actually reached the model's
                        # conversation.  Without this branch the chunk fell through
                        # to the "Unknown chunk type" debug log below, so the
                        # frontend's feedbackDelivered handler never fired and the
                        # status chip could only ever go queued -> undelivered —
                        # reporting loss on every turn, including the ones that
                        # delivered correctly.
                        logger.debug(f"🔄 FEEDBACK_DELIVERED relayed: {chunk.get('message', '')[:60]}")
                        yield f"data: {json.dumps(chunk)}\n\n"
                    elif chunk.get('type') == 'throttling_error':
                        # Pass through throttling errors to frontend for inline display
                        yield f"data: {json.dumps(chunk)}\n\n"
                    elif chunk.get('type') in ('processing', 'processing_state'):
                        # Forward processing/thinking heartbeats to frontend
                        yield f"data: {json.dumps(chunk)}\n\n"
                    elif chunk.get('type') == 'diff_wait':
                        # Awaiting-apply indicator; see design/await-diff-apply.md.
                        yield f"data: {json.dumps(chunk)}\n\n"
                    elif chunk.get('type') == 'iteration_continue':
                        # Send heartbeat to flush stream before next iteration
                        yield f"data: {json.dumps({'heartbeat': True, 'type': 'heartbeat'})}\n\n"
                    elif chunk.get('type') == 'thinking':
                        # Forwarded verbatim.  MUST be registered here: the
                        # else branch below drops unrecognised chunk types at
                        # debug level, so an unregistered thinking chunk would
                        # vanish silently and present exactly like the API
                        # withholding reasoning — a failure mode with no
                        # visible symptom to debug from.
                        yield f"data: {json.dumps(chunk)}\n\n"
                    else:
                        logger.debug(f"Unknown chunk type: {chunk.get('type')}")
                
                # After streaming completes, validate any diffs
                if accumulated_content and ENABLE_DIFF_VALIDATION and not _background:
                    # Track events to yield after validation
                    validation_events = []
                    
                    def send_sse_event(event_type: str, data: dict):
                        """Collect SSE events during validation to yield later."""
                        validation_events.append({"type": event_type, **data})
                    
                    try:
                        validation_feedback = await asyncio.wait_for(
                            asyncio.to_thread(
                                validation_hook.validate_and_enhance,
                                content=accumulated_content,
                                model_messages=messages,
                                send_event=send_sse_event
                            ),
                            timeout=30,
                        )
                    except asyncio.TimeoutError:
                        logger.error("⏰ Diff validation timed out after 30s, skipping")
                        validation_feedback = None
                    except (OSError, ValueError, json.JSONDecodeError, RuntimeError) as e:
                        logger.error(f"❌ Diff validation failed: {e}")
                        validation_feedback = None
                    
                    # Yield any events that were collected during validation
                    for event in validation_events:
                        yield f"data: {json.dumps(event)}\n\n"
                    
                    # If validation failed
                    if validation_feedback:
                        # Get validation summary to log specifics
                        summary = validation_hook.get_validation_summary()
                        
                        # Log with clear breakdown
                        logger.error("=" * 80)
                        logger.error("🚨 DIFF VALIDATION FAILED 🚨")
                        logger.error("=" * 80)
                        logger.error(f"Total diffs: {summary['total_validated']}")
                        logger.error(f"  ✅ Passed: {summary['successful']} diffs")
                        
                        if summary['successful_files']:
                            for file in summary['successful_files']:
                                logger.error(f"     • {file}")
                        
                        logger.error(f"  ❌ Failed: {summary['failed']} diff(s)")
                        
                        if summary['failed_details']:
                            for detail in summary['failed_details']:
                                logger.error(f"     • Diff #{detail['diff_number']}: {detail['file_path']}")
                                logger.error(f"       Reason: {detail['reason'][:100]}...")
                        
                        logger.error("")
                        logger.error("Model feedback (targeted to failed diff only):")
                        logger.error(validation_feedback[:500] + "..." if len(validation_feedback) > 500 else validation_feedback)
                        logger.error("=" * 80)
                        
                        # Notify frontend about context enhancement
                        if validation_hook.added_files:
                            yield f"data: {json.dumps({'type': 'context_sync', 'added_files': validation_hook.added_files, 'reason': 'diff_validation'})}\n\n"
                            logger.info(f"📂 Context enhanced with: {validation_hook.added_files}")
                            validation_hook.added_files = []
                        
                        # No rewind - model will naturally acknowledge and continue
                        logger.info(f"📝 Requesting corrected diff for {summary['failed']} file(s)")
                        
                        # Add feedback to messages and restart generation
                        
                        # Scope the restart to an APPEND-style amendment. The
                        # frontend has already committed the prior answer to the
                        # transcript (we don't rewind), so a bare replay makes the
                        # model re-derive the whole response — the user sees the
                        # full answer twice. Constrain it to: a one-line note of
                        # what failed, then the corrected diff, nothing else.
                        #
                        # Validation only checked DIFF APPLICABILITY, so the prompt
                        # must NOT assert the rest of the prior answer was correct —
                        # that would be a false signal about something never verified.
                        enhanced_feedback = (
                            validation_feedback
                            + "\n\n---\n"
                            "IMPORTANT — how to respond to this:\n"
                            "Your previous response has already been shown to the "
                            "user and remains visible. Only the diff(s) named above "
                            "failed to apply; nothing else about your prior response "
                            "has been checked, so do not characterize it as correct "
                            "or restate its conclusions.\n"
                            "Respond with ONLY:\n"
                            "  1. A brief note (1-2 sentences) of what was wrong with "
                            "the failed diff.\n"
                            "  2. The corrected diff.\n"
                            "Do NOT re-derive, re-explain, or repeat any analysis, "
                            "prose, or tool output from your previous response."
                        )
                        # The response that was just streamed, as the assistant
                        # turn the feedback answers.  ``messages`` is the request
                        # as it was sent; without this the correction pass sees
                        # the user's question followed directly by "your response
                        # refers to a diff" and has no response to refer to
                        # (2026-11-30: it replied "I have no record of a prior
                        # response" and emitted nothing).
                        messages.append(AIMessage(content=accumulated_content))
                        messages.append(HumanMessage(content=enhanced_feedback))
                        
                        # Transition marker. 'rejected' names each refused fence by
                        # content hash so the frontend can mark THAT diff
                        # unappliable and say why before the correction streams;
                        # until now the frontend logged this event and dropped
                        # it, so the user saw silence and then a second diff
                        # whose relationship to the first was only guessed.
                        separator_content = (
                            '\n\n---\n\n**Supplying the missing diff:**\n\n'
                            if getattr(validation_hook, 'phantom_reference', None)
                            else '\n\n---\n\n**Correcting failed diff(s):**\n\n')
                        yield f"data: {json.dumps({'type': 'validation_retry', 'content': separator_content, 'rejected': list(getattr(validation_hook, 'last_rejected', None) or [])})}\n\n"
                        
                        # Generate again with the feedback
                        logger.info("🔄 Restarting stream with validation feedback")
                        # Same hold and feedback channel as the first pass: the
                        # diff this pass supplies is waited for like any other
                        # (a "Supplying the missing diff" pass was not, 2026-12-25).
                        async for retry_chunk in executor.stream_with_tools(messages, tools=mcp_tools, conversation_id=conversation_id, project_root=project_root,
                                                                            feedback_key=background_turn.feedback_key(conversation_id) if _background else None,
                                                                            hold_for_diff_apply=body.get("config", {}).get("hold_for_diff_apply", True)):
                            if retry_chunk.get('type') == 'text':
                                yield f"data: {json.dumps({'content': retry_chunk.get('content', '')})}\n\n"
                            elif retry_chunk.get('type') == 'tool_start':
                                yield f"data: {json.dumps({'tool_start': retry_chunk})}\n\n"
                            elif retry_chunk.get('type') == 'tool_execution':
                                yield f"data: {json.dumps({'tool_execution': retry_chunk})}\n\n"
                            elif retry_chunk.get('type') == 'tool_display':
                                yield f"data: {json.dumps({'tool_result': retry_chunk})}\n\n"
                                _cap = capability_used_event(retry_chunk)
                                if _cap:
                                    yield f"data: {json.dumps(_cap)}\n\n"
                                _ref = pickup_from_tool_display(retry_chunk, project_root)
                                if _ref:
                                    _ref_pickups.append(_ref)
                            elif retry_chunk.get('type') == 'throttling_error':
                                yield f"data: {json.dumps(retry_chunk)}\n\n"
                            elif retry_chunk.get('type') in ('continuation_rewind', 'continuation_failed', 'tool_group_end'):
                                yield f"data: {json.dumps(retry_chunk)}\n\n"
                            elif retry_chunk.get('type') in ('consent_opened', 'consent_answered', 'context_recovery'):
                                yield f"data: {json.dumps(retry_chunk)}\n\n"
                            elif retry_chunk.get('type') == 'feedback_delivered':
                                # Same confirmation contract as the main loop above.
                                yield f"data: {json.dumps(retry_chunk)}\n\n"
                            elif retry_chunk.get('type') == 'diff_wait':
                                # The apply-wait chip for this pass's diffs.
                                yield f"data: {json.dumps(retry_chunk)}\n\n"
                            elif retry_chunk.get('type') == 'heartbeat':
                                # Keeps the connection alive while the hold waits.
                                yield f"data: {json.dumps({'heartbeat': True, 'type': 'heartbeat'})}\n\n"
                            elif retry_chunk.get('type') in ('processing', 'processing_state'):
                                # The waiting-for-model spinner once the hold resumes.
                                yield f"data: {json.dumps(retry_chunk)}\n\n"
                            elif retry_chunk.get('type') == 'stream_end':
                                if retry_chunk.get('reason'):
                                    yield f"data: {json.dumps({'type': 'stream_end', 'reason': retry_chunk.get('reason')})}\n\n"
                                break
                    else:
                        # Only log success banner if diffs were actually validated
                        summary = validation_hook.get_validation_summary()
                        if summary['total_validated'] > 0:
                            logger.info("=" * 80)
                            logger.info("✅ POST-STREAM DIFF VALIDATION PASSED ✅")
                            logger.info("=" * 80)
                            logger.info(f"All {summary['total_validated']} diff(s) validated successfully")
                            logger.info("=" * 80)
                
                # Always send done message at the end
                # Log complete response at INFO level before sending done marker
                if accumulated_content and accumulated_content.strip():
                    logger.info("=" * 80)
                    logger.info(f"🤖 COMPLETE MODEL RESPONSE ({len(accumulated_content)} characters):")
                    logger.info(accumulated_content)
                    logger.info("=" * 80)
                
                # 📎 one chat-record write for this turn's reference pickups
                # and citations.  Off the loop: it rewrites the chat file.
                # Before the done frame: the references_updated frame below is
                # what makes the context-bar line re-fetch, and the client
                # stops reading at done.
                if conversation_id and (_ref_pickups or accumulated_content.strip()):
                    try:
                        _ref_counts = await asyncio.to_thread(
                            record_reference_turn, conversation_id, project_root,
                            _ref_pickups, accumulated_content,
                            turn_index(chat_history))
                        if _ref_counts and any(_ref_counts.values()):
                            yield f"data: {json.dumps({'type': 'references_updated', 'conversation_id': conversation_id, **_ref_counts})}\n\n"
                    except Exception as _ref_err:
                        logger.debug(f"Reference recording failed (non-fatal): {_ref_err}")

                yield f"data: {json.dumps({'done': True})}\n\n"

                # Schedule background memory work AFTER yielding done so the
                # event loop delivers the SSE frame to the client before these
                # tasks compete for the event loop.  A single sleep(0) lets the
                # networking layer flush the done frame before the tasks are
                # even created.
                if accumulated_content and accumulated_content.strip():
                    await asyncio.sleep(0)
                    # Apply retrieval feedback so importance bumps happen before
                    # extraction's UPDATE/corroboration logic checks importance.
                    try:
                        from app.memory import apply_feedback
                        asyncio.create_task(
                            apply_feedback(conversation_id, accumulated_content))
                    except (ImportError, OSError, RuntimeError) as fb_err:
                        logger.debug(f"Memory feedback dispatch failed (non-fatal): {fb_err}")
                    # Fire-and-forget: extract memories from the conversation.
                    try:
                        from app.memory import run_post_conversation_extraction
                        # Resolve project name/path for memory scoping.
                        # project_root is already in scope from the request body.
                        _mem_project_name = None
                        _mem_project_path = project_root
                        if _mem_project_path:
                            try:
                                from app.storage.projects import ProjectStorage
                                _ps = ProjectStorage(get_ziya_home())
                                _proj = _ps.get_by_path(_mem_project_path)
                                _mem_project_name = _proj.name if _proj else None
                            except (ImportError, KeyError, AttributeError):
                                pass
                        # Build a lightweight message list from the LangChain
                        # messages used for this request (already in scope).
                        extraction_messages = []
                        for m in messages:
                            role = getattr(m, 'type', getattr(m, 'role', 'unknown'))
                            content = getattr(m, 'content', '')
                            if isinstance(content, str) and content.strip():
                                extraction_messages.append({"role": role, "content": content})
                        asyncio.create_task(
                            run_post_conversation_extraction(
                                extraction_messages, conversation_id,
                                project_name=_mem_project_name,
                                project_path=_mem_project_path)
                        )
                    except (ImportError, OSError, RuntimeError) as mem_err:
                        logger.debug(f"Memory extraction dispatch failed (non-fatal): {mem_err}")
                
                logger.debug(f"🚀 DIRECT_STREAMING: Completed streaming with {chunk_count} chunks")
                return
                
            except ValueError as ve:
                # Expected error for non-Bedrock endpoints - fall through to LangChain silently
                # BUT only if no content has been streamed yet.  If content was
                # already yielded (chunk_count > 0), falling through would cause
                # the LangChain path to replay the entire conversation from
                # scratch, duplicating everything in the frontend accumulator.
                if chunk_count > 0:
                    logger.warning(
                        f"🚀 DIRECT_STREAMING: ValueError after {chunk_count} chunks "
                        f"sent — NOT falling through to LangChain: {ve}"
                    )
                    yield f"data: {json.dumps({'done': True})}\n\n"
                    return
                # No content streamed yet — return error to client
                logger.warning(f"🚀 DIRECT_STREAMING: {ve} (pre-stream)")
                yield f"data: {json.dumps({'error': f'Model initialization error: {sanitize_client_error(ve, max_len=200)}', 'error_type': 'ValueError'})}\n\n"
                yield f"data: {json.dumps({'done': True})}\n\n"
                return
            except (Exception, ServiceInfraError) as e:  # Intentionally broad: STE can raise API/auth/config errors
                # Falls back to LangChain path — must catch everything to avoid aborting
                error_str = str(e)
                error_details = traceback.format_exc()
                logger.error(f"🚀 DIRECT_STREAMING: Error in StreamingToolExecutor: {e}")
                logger.error(f"🚀 DIRECT_STREAMING: Full traceback:\n{error_details}")
                
                # Check for auth/credential errors.  is_auth_failure excludes a
                # credential fetch that died on the network BEFORE asking the
                # provider, so a plugin override cannot label an outage "auth".
                from app.plugins import get_active_auth_provider
                auth_provider = get_active_auth_provider()
                from app.utils.custom_exceptions import (
                    KnownCredentialException, ProviderUnreachableException)
                from app.utils.infra_errors import (
                    authorization_denial, authorization_error_chunk,
                    is_auth_failure, is_network_failure_text)
                # Accepted identity, refused role: its own error type, not
                # retryable, never the "credentials expired" template.
                _denial = authorization_denial(error_str)
                if _denial:
                    _authz_chunk = authorization_error_chunk(
                        _denial, error_str, auth_provider,
                        message=str(e) if isinstance(e, KnownCredentialException) else None)
                    yield f"data: {json.dumps(_authz_chunk)}\n\n"
                    return
                is_auth_error = is_auth_failure(e, auth_provider)
                
                if is_auth_error:
                    # Same rationale as StreamingToolExecutor._classify_and_handle_error:
                    # a KnownCredentialException's own message is already specific
                    # (e.g. profile-not-found with the list of available profiles),
                    # so it must not be overwritten by the generic provider template.
                    if isinstance(e, KnownCredentialException):
                        error_message = str(e)
                    else:
                        error_message = auth_provider.get_credential_help_message() if auth_provider else "AWS credentials have expired."
                    yield f"data: {json.dumps({'error': error_message, 'error_type': 'authentication_error', 'can_retry': True})}\n\n"
                    return
                
                # The credential pre-flight could not reach STS at all.  Its
                # message is specific (host, cause, "check your network"), and
                # 'connection_error' is the type the frontend renders as a
                # "Connection Failed" banner with a retry button.
                if isinstance(e, ProviderUnreachableException):
                    yield f"data: {json.dumps({'error': str(e), 'error_type': 'connection_error', 'can_retry': True})}\n\n"
                    return
                
                # Check for connectivity errors
                if (is_network_failure_text(error_str) or
                        any(indicator in error_str.lower() for indicator in ['lookup', 'network', 'connection'])):
                    yield f"data: {json.dumps({'error': 'Network connectivity issue. Please check your internet connection and try again.', 'error_type': 'connectivity'})}\n\n"
                    return
                
                # Generic error - always send to frontend
                yield f"data: {json.dumps({'error': f'Error: {sanitize_client_error(e, max_len=200)}', 'error_type': type(e).__name__})}\n\n"
                return
        
        # No question provided — nothing to stream
        logger.warning("stream_chunks: No question in request body")
        yield f"data: {json.dumps({'error': 'No question provided', 'error_type': 'missing_input'})}\n\n"
        yield f"data: {json.dumps({'done': True})}\n\n"

# Folder/cache management — delegated to app.services.folder_service
from app.services.folder_service import (
    _folder_cache, _cache_lock, _explicit_external_paths,
    invalidate_folder_cache, is_path_explicitly_allowed,
    add_file_to_folder_cache, update_file_in_folder_cache,
    remove_file_from_folder_cache, add_external_path_to_cache,
    add_directory_to_folder_cache, _schedule_broadcast,
    broadcast_file_tree_update, get_cached_folder_structure,
    collect_leaf_file_keys as _collect_leaf_file_keys,
    collect_documentation_file_keys as _collect_documentation_file_keys,
    restore_external_paths_for_project as _restore_external_paths_for_project,
    active_file_tree_connections,
    set_main_event_loop as _set_folder_service_event_loop,
)

# Re-export model route functions for backward compatibility
from app.routes.model_routes import get_config, get_available_models, get_current_model, get_model_capabilities
# Import scan progress from directory_util
# from app.utils.directory_util import get_scan_progress, cancel_scan, _scan_progress


