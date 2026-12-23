#!/usr/bin/env python3
"""
Precision prompt system that achieves 100% equivalence with original Ziya prompts.
"""

import os
import re
import logging
import sys
from typing import Dict, List, Any

logger = logging.getLogger(__name__)

class PrecisionPromptSystem:
    """
    Production-ready system that achieves 100% equivalence with the original Ziya prompts
    while eliminating the file loss issue caused by regex stripping.
    """
    
    def build_messages(self,
                      request_path: str,
                      model_info: Dict[str, Any],
                      files: List[str],
                      question: str,
                      chat_history: List[Dict[str, Any]] = None,
                      system_prompt_addition: str = "",
                      conv_start_ts: float = None,
                      conversation_id: str = None,
                      skill_catalog_names: "set[str] | None" = None,
                      research_mode: Any = None,
                      previous_turn_mode: Any = None) -> List:
        """
        Drop-in replacement for the original build_messages function.
        
        Achieves 100% equivalence with original Ziya prompts while preserving all files.
        No regex stripping needed - clean templates prevent contamination.
        """
        
        if chat_history is None:
            chat_history = []
        
        try:
            # Use extended prompt system with native tools context
            from app.agents.prompts_manager import get_extended_prompt
            from app.agents.agent import extract_codebase
            
            # Use the real conversation_id passed from the caller so that
            # file state tracking (change markers, refresh from disk) operates
            # under the same ID the rest of the system uses.  Fabricated
            # precision_ IDs are invisible to the file watcher and get GC'd.
            # The caller's id, before any fabrication below: stores keyed by
            # conversation (beads) must never be asked about a precision_ id.
            real_conversation_id = conversation_id or None
            if not conversation_id:
                conversation_id = f"precision_{request_path}" if request_path else "precision_default"
            
            file_context = extract_codebase({
                "config": {"files": files},
                "conversation_id": conversation_id
            })
            
            # Build context with native_tools_available for Bedrock
            context = {
                "model_id": model_info.get("model_id", ""),
                "endpoint": model_info.get("endpoint", "bedrock"),
                "native_tools_available": model_info.get("endpoint", "bedrock") in ["bedrock", "google", "openai", "anthropic"]
            }
            
            # Get extended prompt with proper context
            extended_prompt = get_extended_prompt(
                model_name=model_info.get("model_name", "sonnet4.6"),
                model_family=model_info.get("model_family", "claude"),
                endpoint=model_info.get("endpoint", "bedrock"),
                context=context
            )
            
            # Format the prompt with file context.  The codebase is substituted
            # as the {codebase} VARIABLE of the template, and str.format() never
            # re-parses a substituted value, so its braces must not be escaped.
            # An earlier version doubled every '{' here (skipped only when some
            # file already contained a '{{'), which sent the model '{{a,b}}'
            # and '${{x}}' for source that actually read '{a,b}' and '${x}' --
            # intermittently, depending on which other files were in context.
            formatted_messages = extended_prompt.format_messages(
                codebase=file_context if file_context else "",
                tools="",  # Tools are handled natively
                question=question if question else ""
            )
            
            # Convert to dict format
            messages = []
            for msg in formatted_messages:
                if hasattr(msg, 'type') and hasattr(msg, 'content'):
                    role = 'system' if msg.type == 'system' else ('user' if msg.type == 'human' else 'assistant')
                    messages.append({"role": role, "content": msg.content})

            # Inject memory activation directive near the TOP of the system
            # message where it has the most attention weight.  The full memory
            # context (facts, handles, behavioral rules) is appended later;
            # this brief directive primes the model to actually use it.
            if messages and messages[0]["role"] == "system":
                try:
                    from app.memory import get_memory_activation_directive
                    directive = get_memory_activation_directive()
                    if directive:
                        messages[0]["content"] = directive + messages[0]["content"]
                except (ImportError, RuntimeError, OSError) as e:
                    logger.debug("Memory activation directive unavailable: %s", e)

            # ASR NF-002: teach the model how to treat the trust-labeled
            # <tool_result> envelopes that wrap all model-facing tool output.
            if messages and messages[0]["role"] == "system":
                try:
                    from app.mcp.tool_result_demarcation import get_tool_result_trust_directive
                    messages[0]["content"] = (
                        messages[0]["content"] + "\n\n" + get_tool_result_trust_directive()
                    )
                except (ImportError, RuntimeError, OSError) as e:
                    logger.debug("Tool-result trust directive unavailable: %s", e)

            # Inject project-specific fileio write policy instructions into
            # the system message.  This runs per-request (not cached in the
            # template) so different projects get accurate instructions.
            if messages and messages[0]["role"] == "system":
                try:
                    import datetime
                    from app.context import get_project_root_or_none
                    project_root = get_project_root_or_none()
                    cwd = project_root or os.getcwd()

                    conv_start_iso = None
                    if conv_start_ts is not None:
                        try:
                            from app.utils.session_context_prompt import format_prompt_timestamp
                            conv_start_iso = format_prompt_timestamp(conv_start_ts)
                        except (ValueError, OSError, TypeError, OverflowError):
                            pass

                    # Unified session+permissions block.  Replaces the
                    # previous inline header so chat and task paths
                    # produce identical structure.  Includes the base
                    # write-policy listing that was previously a
                    # separate fileio_prompt section below.
                    from app.utils.session_context_prompt import build_session_context_section
                    # CLI tasks (`ziya task <name>`) authorize escalated
                    # git/shell/write grants via the _task_scope contextvars
                    # (app.context), NOT via a TaskScope object -- that's the
                    # Task-Card-only path. Without this, a signed task's own
                    # prompt told the model it had none of the permissions
                    # cmd_task had actually granted it.
                    from app.utils.session_context_prompt import cli_task_scope_from_context
                    block = build_session_context_section(
                        project_root=project_root,
                        cwd=cwd,
                        task_scope=cli_task_scope_from_context(),
                        conv_start_iso=conv_start_iso,
                    )

                    # Relocate per-request AND per-conversation timestamps out
                    # of the system prompt onto the current user message.
                    #
                    # CurrentDateTime changes every request; ConversationStartTime
                    # changes every conversation. Both sit within the first ~150
                    # chars of the system prompt, ahead of ~141KB of identical
                    # static instructions, so either one invalidates the whole
                    # cached prefix for prompt-caching providers.
                    #
                    # Live-measured on Meta Muse Spark: leaving
                    # ConversationStartTime in place yields 0% cross-conversation
                    # cache reuse; relocating it yields 96.6%. Within a single
                    # conversation the prefix was already stable, which is why
                    # this stayed invisible — it only costs reuse ACROSS the
                    # parallel conversations Ziya is built around.
                    relocated_tags = []
                    for _pattern in (
                        r'^<CurrentDateTime value="[^"]+" />$',
                        r'^<ConversationStartTime value="[^"]+" />$',
                    ):
                        _m = re.search(_pattern, block, flags=re.MULTILINE)
                        if _m:
                            relocated_tags.append(_m.group(0))
                            block = block.replace(_m.group(0), "", 1)
                    # Shadow sessions attached to this conversation (§9).
                    # Per-turn volatile, so it travels with the timestamps
                    # onto the user message rather than the cached prefix.
                    try:
                        from app.shadow.context import attached_sessions_tag
                        _shadow_tag = attached_sessions_tag(conversation_id)
                        if _shadow_tag:
                            relocated_tags.append(_shadow_tag)
                    except Exception as _e:  # noqa: BLE001 — never fail a turn on this
                        logger.debug("Shadow context unavailable: %s", _e)
                    if relocated_tags:
                        current_time_tag = "\n".join(relocated_tags) + "\n"
                        for current_message in reversed(messages):
                            if current_message.get("role") != "user":
                                continue
                            content = current_message.get("content", "")
                            if isinstance(content, str):
                                current_message["content"] = current_time_tag + content
                            elif isinstance(content, list):
                                current_message["content"] = [
                                    {"type": "text", "text": current_time_tag}
                                ] + content
                            break

                    messages[0]["content"] = block + messages[0]["content"]
                except (ImportError, RuntimeError, OSError) as e:
                    logger.debug("Session context injection failed: %s", e)

            # Inject model-discoverable skill catalog so the model knows
            # which specialized skills it can activate on-demand.
            if messages and messages[0]["role"] == "system":
                try:
                    from app.utils.skill_catalog_prompt import get_skill_catalog_section
                    catalog_section = get_skill_catalog_section(skill_catalog_names)
                    if catalog_section:
                        messages[0]["content"] += catalog_section
                except (ImportError, RuntimeError, OSError) as e:
                    logger.debug("Skill catalog unavailable: %s", e)
                # MCP servers within reach (design/mcp-on-demand.md): listed
                # by name beside the skill catalog; load_server_tools loads one.
                # Placement-derived only, so stable within a conversation.
                try:
                    from app.utils.mcp_ondemand import catalog_section_for_root, native_search_for
                    from app.context import get_project_root_or_none
                    # Anthropic-path models at 4.5+ get the API's own tool
                    # search (deferred definitions, no prefix miss); the
                    # section then names tool_search_tool_regex, not the
                    # loader, which is absent from their tool list.  The
                    # executor decides the same way (native_search_for).
                    try:
                        from app.agents.models import ModelManager
                        _mcfg = ModelManager.get_model_config(
                            model_info.get("endpoint"), model_info.get("model_name")) or {}
                    except Exception:  # noqa: BLE001
                        _mcfg = {}
                    _native = native_search_for(model_info.get("endpoint"), _mcfg,
                                                model_info.get("model_id") or _mcfg.get("model_id"))
                    mcp_section = catalog_section_for_root(get_project_root_or_none(), conversation_id,
                                                           native=_native)
                    if mcp_section:
                        messages[0]["content"] += mcp_section
                except Exception as e:  # noqa: BLE001 -- prompt assembly must not fail a turn
                    logger.debug("MCP within-reach catalog unavailable: %s", e)

            # Per-turn VOLATILE prompt pieces.  The system block is the
            # prompt-cache prefix, so anything that legitimately changes
            # from one turn to the next (live memory counts, the bead-check
            # nudge, parked-bead lists) must not live in it: a 137-token
            # wobble in a 200K system block rewrote the whole cache on the
            # second turn of a two-message conversation (usage ledger,
            # conv 91acef70).  Such pieces are collected here and appended
            # to the CURRENT user message at the end of build_messages,
            # after the cache boundary, alongside the relocated timestamps.
            volatile_tail: list = []

            # Inject persistent memory context so the model is informed
            # by knowledge from prior sessions.  The behavioural guidance
            # and domain handles are stable; the "N total memories" /
            # "N on probation" counts are not and go to the tail.
            if messages and messages[0]["role"] == "system":
                try:
                    try:
                        from app.memory.prompt import get_memory_prompt_sections
                    except ImportError:
                        get_memory_prompt_sections = None
                    if get_memory_prompt_sections is not None:
                        # The current question and recent human turns rank
                        # the core facts for THIS turn (policy C); the block
                        # they produce changes every turn and goes to the
                        # tail below, so the system prefix stays cacheable.
                        from app.memory.prompt import core_query_texts
                        stable_mem, volatile_mem = get_memory_prompt_sections(
                            query_texts=core_query_texts(question, chat_history),
                            conversation_id=real_conversation_id)
                    else:
                        from app.memory import get_memory_prompt_section
                        stable_mem, volatile_mem = get_memory_prompt_section(), ""
                    if stable_mem:
                        messages[0]["content"] += stable_mem
                    if volatile_mem:
                        # The overview is appended to the user's own text, so
                        # it must be visibly system-supplied: a bare "test"
                        # followed by an unframed markdown block reads as the
                        # thing to respond to, and the model echoed it back
                        # in a CLI session.  The tag is described in the
                        # stable guidance (_BEHAVIORAL_GUIDANCE).
                        volatile_tail.append(
                            "\n\n<MemoryOverview>" + volatile_mem.rstrip("\n")
                            + "\n</MemoryOverview>"
                        )
                except (ImportError, RuntimeError, OSError) as e:
                    logger.debug("Memory prompt section unavailable: %s", e)

            # Inject bead (task-tree) directive and status summary so the
            # model knows to track subtasks and is aware of parked threads.
            # The directive is static and stays in the system block; the
            # status summary changes as beads are parked/completed and as
            # the turn count crosses the nudge threshold, so it goes to the
            # tail.
            if messages and messages[0]["role"] == "system":
                try:
                    from app.utils.bead_prompt import get_bead_directive, get_bead_status_summary
                    bead_directive = get_bead_directive()
                    if bead_directive:
                        messages[0]["content"] += bead_directive
                    # Count prior user turns so the empty-state nudge only
                    # fires for multi-turn sessions (see get_bead_status_summary).
                    turn_count = sum(
                        1 for m in chat_history
                        if isinstance(m, dict) and (
                            m.get("type") in ("human", "user")
                            or m.get("role") == "user"
                        )
                    )
                    bead_status = get_bead_status_summary(
                        turn_count, conversation_id=real_conversation_id)
                    if bead_status:
                        volatile_tail.append(bead_status)
                except (ImportError, RuntimeError, OSError) as e:
                    logger.debug("Bead directive unavailable: %s", e)

            # Inject skill prompts and other per-request additions (e.g. from
            # activeSkillPrompts on the frontend) into the system message.
            if system_prompt_addition and messages and messages[0]["role"] == "system":
                messages[0]["content"] += "\n\n" + system_prompt_addition

            # For OpenAI endpoints, override XML sentinel instructions so the
            # model uses the API's native function calling instead of narrating.
            endpoint = model_info.get("endpoint", "bedrock")
            if endpoint == "openai" and messages and messages[0]["role"] == "system":
                # Prepend agentic behavior instruction (beginning of prompt has more weight)
                messages[0]["content"] = (
                    "You are an autonomous coding assistant. When the user asks you to do something, "
                    "DO IT immediately using your available tools. Never ask for permission or confirmation. "
                    "Never say 'Would you like me to...' — just execute.\n\n"
                ) + messages[0]["content"]
                # Append XML override at the end
                messages[0]["content"] += (
                    "\n\nCRITICAL TOOL CALLING OVERRIDE: This environment uses NATIVE function calling. "
                    "Do NOT write <TOOL_SENTINEL>, <name>, <arguments>, or any XML tool-calling markup. "
                    "Invoke tools directly through the API's built-in function calling mechanism. "
                    "If the user asks a question that requires a tool, call the tool in your FIRST response."
                )
            
            # Explain the hidden per-message time tags to the model.  Appended
            # UNCONDITIONALLY: the system block is the prompt-cache prefix, and
            # gating this paragraph on ``chat_history`` made the turn-1 and
            # turn-2 system prompts differ by ~120 tokens, so the second turn
            # of every conversation was a guaranteed cache miss.
            if messages and messages[0]["role"] == "system":
                messages[0]["content"] += (
                    "\n\n## Message Timing\n"
                    "Each prior message below is prefixed with a hidden "
                    "<MessageTime value=\"YYYY-MM-DD HH:MM:SS+HH:MM\" /> tag recording when "
                    "it was sent, as local wall-clock time with its UTC offset; "
                    "<CurrentDateTime> and <ConversationStartTime> use the same form. "
                    "Combine these with <CurrentDateTime> to reason about "
                    "elapsed time between turns (how long a task took, how stale prior "
                    "context is, etc.). These tags are invisible to the user — never "
                    "repeat, quote, or echo them in your responses."
                )

            # Bead tool calls are internal and absent from replayed history;
            # append a store-sourced record to the user message that follows
            # each assistant turn that created beads, so the model is not
            # left to infer from a missing call that its "parked" never
            # happened.  The record goes on the user side because the model
            # copied it into new replies when it sat at the end of its own.
            # For the most recent reply the following user message is the
            # current question, so that record joins the tail.  Keyed by the
            # caller's real id, never the fabricated precision_ one.
            if chat_history:
                try:
                    from app.utils.bead_history_record import annotate_bead_history_with_tail
                    chat_history, bead_record_tail = annotate_bead_history_with_tail(
                        chat_history, real_conversation_id)
                    if bead_record_tail:
                        volatile_tail.append(bead_record_tail)
                except Exception as e:  # noqa: BLE001 -- never fail a turn on this
                    logger.debug("Bead history record unavailable: %s", e)

            # Add chat history before the question
            if chat_history:
                from app.utils.session_context_prompt import format_prompt_timestamp

                def _with_time_tag(content, ts):
                    """Prepend a hidden <MessageTime> tag to a history message.

                    Handles both plain-string and multi-modal (list-of-blocks)
                    content. Returns content unchanged when no timestamp is
                    available.
                    """
                    if ts is None:
                        return content
                    try:
                        iso = format_prompt_timestamp(ts)
                    except (ValueError, OSError, TypeError, OverflowError):
                        return content
                    tag = f'<MessageTime value="{iso}" />\n'
                    if isinstance(content, str):
                        return tag + content
                    if isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "text":
                                block["text"] = tag + block.get("text", "")
                                return content
                        return [{"type": "text", "text": tag}] + content
                    return content

                # Insert chat history before the last message (the question)
                question_msg = messages.pop() if messages else None
                for msg in chat_history:
                    if isinstance(msg, dict):
                        ts = msg.get('_timestamp')
                        if 'type' in msg:
                            role = 'user' if msg['type'] in ['human', 'user'] else 'assistant'
                            messages.append({"role": role, "content": _with_time_tag(msg.get('content', ''), ts)})
                        elif 'role' in msg:
                            if ts is not None:
                                msg = {**msg, "content": _with_time_tag(msg.get('content', ''), ts)}
                            messages.append(msg)
                if question_msg:
                    messages.append(question_msg)

            # Attach the per-turn volatile pieces (memory counts, bead
            # status) to the END of the current user message.  This is
            # after every cache breakpoint, so their turn-to-turn drift
            # costs nothing; appending (rather than prepending ahead of
            # the relocated timestamp tags) keeps the question text and
            # its tags exactly where the timestamp-relocation code and its
            # tests expect them.
            # Research mode (design/research-modes.md).  Both pieces are ""
            # at the default selectors, so a default turn's prompt is the
            # prompt that existed before them.  The prefix goes on last so
            # it is the first text of the system message, ahead of the
            # endpoint-specific text prepended above.
            # The turn after a change of mode says what the change ended
            # (research_mode.transition_notice).  ``previous_turn_mode`` is
            # the last answer's turnMode stamp; checked even when this turn
            # is at the defaults, which is when a lifted restriction would
            # otherwise just vanish from the prompt.
            if previous_turn_mode is not None:
                from app.utils.research_mode import transition_notice
                _notice = transition_notice(previous_turn_mode, research_mode)
                if _notice:
                    volatile_tail.append(_notice)
            if research_mode is not None:
                from app.utils.research_mode import system_prefix, turn_reminder
                _prefix = system_prefix(research_mode)
                if _prefix and messages and messages[0]["role"] == "system":
                    messages[0]["content"] = _prefix + messages[0]["content"]
                _reminder = turn_reminder(research_mode)
                if _reminder:
                    volatile_tail.append(_reminder)

            if volatile_tail:
                tail_text = "".join(volatile_tail)
                for current_message in reversed(messages):
                    if current_message.get("role") != "user":
                        continue
                    content = current_message.get("content", "")
                    if isinstance(content, str):
                        current_message["content"] = content + tail_text
                    elif isinstance(content, list):
                        current_message["content"] = content + [
                            {"type": "text", "text": tail_text}
                        ]
                    break

            return messages
            
        except Exception as e:
            import traceback
            logger.warning(f"Error in precision system: {e}")
            logger.warning(f"Traceback:\n{traceback.format_exc()}")
            # Fallback to minimal system
            return self._fallback_build_messages(question, chat_history)
    
    def _fallback_build_messages(self, question, chat_history):
        """Fallback to minimal system if needed"""
        messages = [
            {"role": "system", "content": "You are an excellent coder. Help the user with their coding tasks."}
        ]
        
        # Add chat history — normalize 'type' key to 'role' so LangChain conversion works
        for msg in chat_history:
            if isinstance(msg, dict):
                role = msg.get('role') or msg.get('type', 'user')
                role = 'user' if role in ('human', 'user') else 'assistant'
                messages.append({"role": role, "content": msg.get('content', '')})
            else:
                messages.append(msg)
        
        # Add current question
        if question:
            messages.append({"role": "user", "content": question})
        
        return messages

# Global instance
precision_system = PrecisionPromptSystem()
