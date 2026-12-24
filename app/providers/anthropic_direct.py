"""
Anthropic Direct LLM Provider — streams responses via the native anthropic SDK.

Uses anthropic.AsyncAnthropic for direct API access (no Bedrock intermediary).
Supports prompt caching, native tool calling, and extended thinking.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, AsyncGenerator, Dict, List, Optional

from app.providers.base import (
    ErrorEvent,
    ErrorType,
    LLMProvider,
    ProviderConfig,
    StreamEnd,
    StreamEvent,
    TextDelta,
    ThinkingBlock,
    ThinkingDelta,
    ToolUseEnd,
    ToolUseInput,
    ToolUseStart,
    UsageEvent,
)
from app.providers.error_scrub import scrub_request_id
from app.config.env_registry import ziya_env
from app.utils.logging_utils import get_mode_aware_logger

logger = get_mode_aware_logger(__name__)

# The pre-flight asks count_tokens only when the character estimate is above
# this fraction of the effective limit.  The estimate divides by 3.5 where
# Claude runs nearer 2.4 chars/token, so it can be ~1.5x low; half leaves
# room for that.  A request that slips through is still rejected by the API
# and classified CONTEXT_LIMIT.
_PREFLIGHT_COUNT_FRACTION = 0.5
# count_tokens is advisory: a slow answer is worth less than the estimate.
# The SDK defaults (600 s read, 2 retries) could hold a turn for ~30 min.
_COUNT_TOKENS_TIMEOUT_S = 10.0


class AnthropicDirectProvider(LLMProvider):
    """Streams Claude responses via the Anthropic API directly."""

    def __init__(
        self,
        model_id: str,
        model_config: Dict[str, Any],
        api_key: Optional[str] = None,
    ):
        self.model_id = model_id
        self.model_config = model_config

        try:
            import anthropic
        except ImportError:
            raise ImportError(
                "The 'anthropic' package is required for the Anthropic endpoint. "
                "Install it with: pip install anthropic"
            )

        resolved_key = api_key or os.getenv("ANTHROPIC_API_KEY")
        if not resolved_key:
            raise ValueError("ANTHROPIC_API_KEY not found in environment")

        self.client = anthropic.AsyncAnthropic(api_key=resolved_key)
        logger.info(f"AnthropicDirectProvider: model={model_id}")

    # ------------------------------------------------------------------
    # LLMProvider interface
    # ------------------------------------------------------------------

    async def stream_response(
        self,
        messages: List[Dict[str, Any]],
        system_content: Optional[str],
        tools: List[Dict[str, Any]],
        config: ProviderConfig,
    ) -> AsyncGenerator[StreamEvent, None]:
        request_kwargs = self._build_request(messages, system_content, tools, config)

        # Pre-flight token estimate to avoid hitting the API hard limit.
        # The estimate makes a synchronous count_tokens HTTPS request, so it
        # runs in a worker thread to keep the event loop free.
        preflight_error = await asyncio.to_thread(
            self._check_context_limit, request_kwargs
        )
        if preflight_error:
            yield preflight_error
            return

        max_retries = 4
        # True-doubling throttle backoff, 5s floor: 5, 10, 20, 40, 80s.
        # (Previously base_delay*(2**n)+2 undershot at low n — 4s, 6s,
        # 10s, 18s — barely more than linear before it caught up.)
        throttle_base_delay = 5

        for retry_attempt in range(max_retries + 1):
            content_yielded = False
            tool_use_started = False
            resumable = False  # see ErrorEvent.resumable
            try:
                async for event in self._do_stream(request_kwargs):
                    if isinstance(event, (TextDelta, ThinkingDelta, ToolUseStart)):
                        content_yielded = True
                    if isinstance(event, ToolUseStart):
                        tool_use_started = True
                    yield event
                return  # success
            except Exception as e:
                error_str = str(e)
                classified = self._classify_error(error_str)
                retryable = classified in (ErrorType.THROTTLE, ErrorType.READ_TIMEOUT, ErrorType.OVERLOADED)

                # A from-scratch retry after content has already been
                # yielded APPENDS the retry's full response to the partial
                # text the consumer accumulated (assistant_text += delta) —
                # producing the observed duplicated-message corruption and
                # the spurious turn-end heuristics that ran over the
                # corrupted tail. Once content is out, fail loudly instead;
                # ErrorEvent is already handled cleanly downstream.
                if retryable and content_yielded:
                    logger.warning(
                        f"AnthropicDirectProvider: {classified.name} mid-stream after "
                        f"content was yielded — refusing duplicate-producing retry"
                    )
                    retryable = False
                    # Recoverable one layer up: the orchestrator can rewind to
                    # the last complete line and resume via prefill.  Withheld
                    # once a tool_use block has started, since a text prefill
                    # cannot finish a half-emitted tool call.
                    resumable = not tool_use_started

                if retryable and retry_attempt < max_retries:
                    if classified == ErrorType.THROTTLE:
                        delay = throttle_base_delay * (2 ** retry_attempt)
                    else:
                        delay = 2 * (retry_attempt + 1)
                    logger.warning(
                        f"AnthropicDirectProvider: {classified.name} retry "
                        f"{retry_attempt + 1}/{max_retries + 1} after {delay}s"
                    )
                    await asyncio.sleep(delay)
                    continue

                yield ErrorEvent(
                    message=error_str,
                    error_type=classified,
                    retryable=False,
                    resumable=resumable,
                )
                return

    def build_assistant_message(
        self,
        text: str,
        tool_uses: List[Dict[str, Any]],
        thinking_blocks: Optional[List[Dict[str, Any]]] = None,
        text_index: Optional[int] = None,
        text_segments: Optional[List[Any]] = None,
    ) -> Dict[str, Any]:
        # Blocks are emitted in their ORIGINAL response order when ordering
        # metadata is present (thinking '_index', tool_use 'index',
        # text_index).  With adaptive/interleaved thinking the model emits
        # thinking blocks BETWEEN tool_use blocks, and the API rejects any
        # reordering of them in the latest assistant message ("thinking or
        # redacted_thinking blocks ... cannot be modified").  Without the
        # metadata the classic thinking-first order is kept.
        return {
            "role": "assistant",
            "content": self._ordered_assistant_content(
                text, tool_uses, thinking_blocks, text_index,
                text_segments=text_segments),
        }

    def build_tool_result_message(
        self,
        tool_results: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        blocks = []
        for tr in tool_results:
            blocks.append({
                "type": "tool_result",
                "tool_use_id": tr["tool_use_id"],
                "content": tr["content"],
            })
        return {"role": "user", "content": blocks}

    def prepare_cache_control(
        self,
        messages: List[Dict[str, Any]],
        iteration: int,
    ) -> List[Dict[str, Any]]:
        """Place one conversation cache breakpoint (plus system = 2 of 4).

        Cache the conversation boundary (second-to-last message) so that
        on multi-turn conversations prior turns get reused.

        Applied on every call including iteration 0 — the first call of
        each user turn — otherwise history is never cache-read at turn
        start.  Same fix as BedrockProvider.prepare_cache_control.

        The Anthropic Messages API allows at most 4 cache breakpoints per
        request — the same limit Bedrock enforces, and BedrockMantleProvider
        inherits this method while talking to Bedrock behind the gateway.
        Strip any markers already present in the incoming history so the
        total stays at 1 conversation marker + 1 system marker.
        """
        # Parity with BedrockProvider: honor the diagnostic kill switch.
        if ziya_env("ZIYA_DISABLE_PROMPT_CACHE"):
            logger.info("🧪 PROMPT_CACHE: disabled via ZIYA_DISABLE_PROMPT_CACHE=1")
            return messages

        if len(messages) < 3:
            return messages

        import copy
        messages = copy.deepcopy(messages)

        # Strip stale markers from incoming history — accumulation past
        # the 4-breakpoint limit rejects the request / disables caching.
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict):
                        block.pop("cache_control", None)

        boundary = messages[-2]
        bc = boundary.get("content")
        if isinstance(bc, str):
            boundary["content"] = [{
                "type": "text",
                "text": bc,
                "cache_control": {"type": "ephemeral"},
            }]
        elif isinstance(bc, list) and bc:
            # Never the raw [-1]: a thinking block there is immutable, and
            # stamping it 400s the entire request rather than merely
            # costing a cache hit.  See LLMProvider._stamp_cache_control.
            if not self._stamp_cache_control(bc):
                logger.debug(
                    "🧠 PROMPT_CACHE: boundary message carries only "
                    "reasoning blocks; skipping this breakpoint to keep "
                    "the request legal"
                )

        return messages

    def supports_feature(self, feature_name: str) -> bool:
        from app.utils.mcp_ondemand import native_tool_search_supported
        _model_id = self.model_id if isinstance(self.model_id, str) else ""
        feature_map = {
            "thinking": self.model_config.get("supports_thinking", False),
            "adaptive_thinking": self.model_config.get("supports_adaptive_thinking", False),
            # Signed thinking blocks may be echoed back inside a tool chain so
            # reasoning survives the round-trip.  Inherited by
            # BedrockMantleProvider, which reuses this request/stream path.
            "thinking_passback": (
                self.model_config.get("supports_thinking", False)
                or self.model_config.get("supports_adaptive_thinking", False)
            ),
            "extended_context": False,  # Anthropic direct has 200k natively
            "cache_control": True,
            "assistant_prefill": self.model_config.get("supports_assistant_prefill", True),
            # Anthropic tool_result blocks may carry image content blocks;
            # deliverable only if the model itself has vision.
            "image_tool_results": self.model_config.get("supports_vision", False),
            # Deferred tool definitions + the API's tool search
            # (design/mcp-on-demand.md).  The executor's gate; the prompt
            # builder applies the same model check via native_search_for.
            "tool_search": native_tool_search_supported(self.model_config, _model_id),
        }
        return bool(feature_map.get(feature_name, False))

    @property
    def provider_name(self) -> str:
        return "anthropic"

    def bind(self, **kwargs):
        """Compatibility no-op for the legacy LangChain agent path.

        RetryingChatBedrock.bind() calls model.bind(stop=[...]) at startup;
        pipeline providers handle stop sequences in stream_response instead.
        """
        return self

    def get_num_tokens(self, text: str) -> int:
        """Compatibility shim for the legacy LangChain agent path.

        RetryingChatBedrock.get_num_tokens() delegates here. Uses the same
        chars/token heuristic as _estimate_request_tokens; pipeline providers
        get accurate counts from UsageEvent at stream time instead.
        """
        return int(len(text) / 3.5)

    # ------------------------------------------------------------------
    # Internal: request building
    # ------------------------------------------------------------------

    def _build_request(
        self,
        messages: List[Dict[str, Any]],
        system_content: Optional[str],
        tools: List[Dict[str, Any]],
        config: ProviderConfig,
    ) -> Dict[str, Any]:
        # A search call replayed without its result is a 400 for the whole
        # request (design/mcp-on-demand.md, replay rules).
        from app.utils.mcp_ondemand import drop_unpaired_searches
        messages, _unpaired = drop_unpaired_searches(messages)
        for _mi, _sid, _types in _unpaired:
            logger.warning(
                "🔎 TOOL_SEARCH_UNPAIRED: messages.%d: %s has no "
                "tool_search_tool_result in its message [%s]; removed from "
                "this request", _mi, _sid, ",".join(_types),
            )
        kwargs: Dict[str, Any] = {
            "model": self.model_id,
            "max_tokens": config.max_output_tokens,
            "messages": self.prepare_cache_control(messages, config.iteration),
        }

        if system_content:
            kwargs["system"] = [{
                "type": "text",
                "text": system_content,
                "cache_control": {"type": "ephemeral"},
            }]

        # Temperature — defense-in-depth: some models (e.g. Fable 5 / Mythos
        # class) reject `temperature` with a 400 invalid_request_error
        # ("`temperature` is deprecated for this model"). The ziya_bedrock
        # wrapper strips it upstream on the deployed path, but any caller that
        # builds a ProviderConfig directly (delegates, calibration baseline,
        # tests) re-introduces the 0.3 default. Filter here against the
        # model's declared unsupported_parameters, mirroring
        # BedrockProvider._build_request_body — this method is also inherited
        # by BedrockMantleProvider, where the gap was observed live.
        if config.temperature is not None:
            unsupported = set(self.model_config.get("unsupported_parameters", []) or [])
            if "temperature" not in unsupported:
                kwargs["temperature"] = config.temperature

        if tools and not config.suppress_tools:
            kwargs["tools"] = tools
            if config.tool_choice:
                kwargs["tool_choice"] = {"type": config.tool_choice}

        if config.thinking:
            if config.thinking.mode == "adaptive":
                # Adaptive takes no budget_tokens.  display MUST be set:
                # it defaults to "omitted" on Opus 4.7+/Sonnet 5/Fable 5/
                # Mythos 5, and omitted suppresses every thinking_delta
                # while still billing for the reasoning.  Verified on the
                # bedrock-mantle gateway (which subclasses this provider):
                # fable-5 went from 0 deltas to 47 with this one field.
                # A no-op on models that already default to "summarized".
                # The user's display tier picks which of the two values the
                # API accepts: "quiet" -> omitted, otherwise summarized.
                from app.utils.thinking_options import anthropic_display
                kwargs["thinking"] = {
                    "type": "adaptive", "display": anthropic_display(config.thinking.display),
                }
                # Effort travels in output_config, as on the Bedrock invoke
                # path (BedrockProvider._apply_thinking).  Before this the
                # effort chosen in the model-config modal was dropped here
                # and every request ran at the API default.  Only models
                # that declare supported_efforts get it; an effort the model
                # does not take falls back to its default, as on Bedrock.
                # BedrockMantleProvider inherits this method and gets the same
                # field.  Probed 2026-12-23: mantle passes unknown fields
                # through, but rejects effort 5 ("expected value") and
                # "bogus" ("unknown variant ... expected one of low, medium,
                # ...") with a 400, and passes "low" through validation with
                # no beta header, so effort is a parsed, typed field there.
                # Live on mantle/fable5 the same day: one prompt answered in
                # 17 output tokens at low and 569 at max; without this field
                # it was ~95 at every setting.
                # SDK 0.75 has no typed output_config on client.messages,
                # hence extra_body.
                supported = self.model_config.get("supported_efforts")
                if supported:
                    effort = config.thinking.effort
                    if effort not in supported:
                        fallback = self.model_config.get("thinking_effort_default", "medium")
                        logger.warning(
                            "Effort '%s' not supported by %s, falling back to '%s'",
                            effort, self.model_id, fallback,
                        )
                        effort = fallback
                    if effort in supported:
                        kwargs["extra_body"] = {"output_config": {"effort": effort}}
            elif config.thinking.mode == "enabled":
                # Standard extended thinking requires budget_tokens
                kwargs["thinking"] = {"type": "enabled", "budget_tokens": config.thinking.budget_tokens}

        # Diagnostic: dump the session-dependent request components to disk so
        # an offline probe (scripts/bisect_refusal.py) can reproduce the exact
        # payload. Mirrors BedrockProvider._build_request_body, which had the
        # only such hook — leaving every provider on THIS path (including
        # BedrockMantleProvider) unable to emit the payload it actually sent.
        # That asymmetry mattered: a refusal reproducible only on mantle could
        # not be captured from the refusing endpoint, while the bisector probed
        # the legacy endpoint that did not refuse. Writes once per process; set
        # the env var to a directory path.
        _dump_dir = ziya_env("ZIYA_DUMP_REQUEST_PARTS")
        if _dump_dir and not getattr(AnthropicDirectProvider, "_parts_dumped", False):
            try:
                AnthropicDirectProvider._parts_dumped = True
                _dd = os.path.expanduser(str(_dump_dir))
                os.makedirs(_dd, exist_ok=True)
                _sys = kwargs.get("system")
                if _sys:
                    _text = "".join(
                        b.get("text", "") for b in _sys
                    ) if isinstance(_sys, list) else str(_sys)
                    with open(os.path.join(_dd, "system.txt"), "w",
                              encoding="utf-8") as _f:
                        _f.write(_text)
                if kwargs.get("tools"):
                    with open(os.path.join(_dd, "tools.json"), "w",
                              encoding="utf-8") as _f:
                        json.dump(kwargs["tools"], _f, indent=2)
                # The messages array is dumped here, unlike on the bedrock
                # path: cache_control breadcrumbs and any guard rewriting are
                # applied during _build_request, so the stored conversation
                # alone does not reconstruct what was transmitted.
                with open(os.path.join(_dd, "messages.json"), "w",
                          encoding="utf-8") as _f:
                    json.dump(kwargs.get("messages") or [], _f, indent=2)
                with open(os.path.join(_dd, "params.json"), "w",
                          encoding="utf-8") as _f:
                    json.dump({
                        "provider": self.provider_name,
                        "base_url": str(getattr(self.client, "base_url", "")),
                        "model_id": self.model_id,
                        "max_tokens": kwargs.get("max_tokens"),
                        "thinking": kwargs.get("thinking"),
                        "output_config": (kwargs.get("extra_body") or {}).get("output_config"),
                        "temperature": kwargs.get("temperature"),
                        "message_count": len(kwargs.get("messages") or []),
                    }, _f, indent=2)
                logger.info("🗒️ REQUEST_PARTS: dumped to %s", _dd)
            except Exception as _de:
                logger.warning("🗒️ REQUEST_PARTS dump failed: %s", _de)

        return kwargs

    # ------------------------------------------------------------------
    # Internal: stream parsing
    # ------------------------------------------------------------------

    async def _do_stream(
        self,
        request_kwargs: Dict[str, Any],
    ) -> AsyncGenerator[StreamEvent, None]:
        """Run a single streaming request and yield normalized events."""
        from app.providers.base import PassbackBlock
        from app.utils.mcp_ondemand import is_native_search_request
        active_tools: Dict[int, Dict[str, Any]] = {}  # index -> {id, name, partial_json}
        # Tool-search blocks (server_tool_use, tool_search_tool_result) by
        # index, echoed back verbatim at content_block_stop.  A
        # server_tool_use's input streams as input_json_delta like a tool_use.
        _passback: Dict[int, Dict[str, Any]] = {}
        # The result-block types and ``defer_loading`` exist only in the SDK's
        # beta namespace (0.75.0); the ordinary path stays for every other
        # request so nothing else changes shape.
        _messages = (self.client.beta.messages
                     if is_native_search_request(request_kwargs.get("tools")) else self.client.messages)

        # Completed thinking blocks for reasoning-continuity passback, keyed by
        # content-block index.  Closed by signature_delta — a block without a
        # signature cannot be echoed back and is dropped.
        _thinking_blocks: Dict[int, Dict[str, Any]] = {}

        # The real stop reason arrives on the message_delta event, NOT on
        # message_stop. Emitting a hardcoded "end_turn" at message_stop
        # mislabels a max_tokens truncation as a clean turn-end, so the
        # continuation decider ends the stream mid-answer (observed live on
        # bedrock-mantle / claude-fable-5: a 35-char reply cut mid-token).
        final_stop_reason = "end_turn"
        final_stop_category = None
        final_stop_explanation = None

        async with _messages.stream(**request_kwargs) as stream:
            async for event in stream:
                if event.type == "message_start" and hasattr(event, "message"):
                    usage = getattr(event.message, "usage", None)
                    if usage:
                        yield UsageEvent(
                            input_tokens=getattr(usage, "input_tokens", 0),
                            cache_read_tokens=getattr(usage, "cache_read_input_tokens", 0),
                            cache_write_tokens=getattr(usage, "cache_creation_input_tokens", 0),
                        )

                elif event.type == "message_delta":
                    usage = getattr(event, "usage", None)
                    if usage:
                        yield UsageEvent(output_tokens=getattr(usage, "output_tokens", 0))
                    delta = getattr(event, "delta", None)
                    if delta is not None and getattr(delta, "stop_reason", None):
                        final_stop_reason = delta.stop_reason
                    if delta is not None and getattr(delta, "stop_details", None) is not None:
                        from app.utils.refusal_details import stop_details_fields
                        final_stop_category, final_stop_explanation = (
                            stop_details_fields(delta.stop_details))

                elif event.type == "content_block_start":
                    cb = event.content_block
                    idx = getattr(event, "index", 0)
                    if cb.type == "tool_use":
                        active_tools[idx] = {
                            "id": cb.id,
                            "name": cb.name,
                            "partial_json": "",
                        }
                        yield ToolUseStart(id=cb.id, name=cb.name, index=idx)
                    elif cb.type in ("server_tool_use", "tool_search_tool_result"):
                        try:
                            _blk = cb.model_dump(exclude_none=True)
                        except Exception:  # noqa: BLE001 -- a bare object in tests
                            _blk = {"type": cb.type, **{k: getattr(cb, k) for k in ("id", "name", "tool_use_id", "content") if hasattr(cb, k)}}
                        if cb.type == "server_tool_use":
                            _blk["input"] = {}
                            _blk["_json"] = ""
                        _passback[idx] = _blk
                    elif cb.type == "thinking":
                        _thinking_blocks[idx] = {
                            "type": "thinking", "thinking": "", "signature": None,
                        }
                    elif cb.type == "redacted_thinking":
                        # Opaque encrypted reasoning; captured because passback
                        # is all-or-nothing — dropping one reorders the turn
                        # and the API rejects it.
                        _thinking_blocks[idx] = {
                            "type": "redacted_thinking",
                            "data": getattr(cb, "data", ""),
                        }

                elif event.type == "content_block_delta":
                    idx = getattr(event, "index", 0)
                    delta = event.delta

                    if delta.type == "text_delta":
                        yield TextDelta(content=delta.text, index=idx)

                    elif delta.type == "thinking_delta":
                        _t = getattr(delta, "thinking", "")
                        if idx in _thinking_blocks:
                            _thinking_blocks[idx]["thinking"] += _t
                        yield ThinkingDelta(content=_t)

                    elif delta.type == "signature_delta":
                        # Signature that lets the API verify a thinking block
                        # echoed back inside a tool chain.  Never captured on
                        # this path before, so reasoning could not survive a
                        # round-trip and was re-derived every iteration.
                        _sig = getattr(delta, "signature", "")
                        if idx in _thinking_blocks and _sig:
                            _thinking_blocks[idx]["signature"] = _sig

                    elif delta.type == "input_json_delta":
                        partial = delta.partial_json
                        if idx in active_tools:
                            active_tools[idx]["partial_json"] += partial
                            yield ToolUseInput(partial_json=partial, index=idx)
                        elif idx in _passback:
                            _passback[idx]["_json"] += partial

                elif event.type == "content_block_stop":
                    idx = getattr(event, "index", 0)
                    _tb = _thinking_blocks.pop(idx, None)
                    if _tb is not None:
                        if _tb["type"] == "redacted_thinking":
                            yield ThinkingBlock(
                                block_type="redacted_thinking",
                                data=_tb.get("data", ""), index=idx,
                            )
                        elif _tb.get("signature"):
                            yield ThinkingBlock(
                                content=_tb["thinking"],
                                signature=_tb["signature"], index=idx,
                            )
                        else:
                            # Unsigned readable block: surfaced with
                            # signature=None instead of silently
                            # dropped — a silent drop here gapped the
                            # turn and shifted every later block out of
                            # its original position, the same "cannot
                            # be modified" 400.  The assembler skips
                            # ALL thinking passback for the turn.
                            logger.warning(
                                "🧠 THINKING_PASSBACK: thinking block "
                                "index=%s closed without a signature "
                                "(len=%d) — thinking passback will be "
                                "skipped for this turn",
                                idx, len(_tb.get("thinking", "")),
                            )
                            yield ThinkingBlock(
                                content=_tb.get("thinking", ""),
                                signature=None, index=idx,
                            )
                    _pb = _passback.pop(idx, None)
                    if _pb is not None:
                        raw = _pb.pop("_json", "")
                        if _pb.get("type") == "server_tool_use":
                            try:
                                _pb["input"] = json.loads(raw) if raw else {}
                            except json.JSONDecodeError:
                                _pb["input"] = {}
                            logger.info(f"🔎 TOOL_SEARCH: {_pb.get('name')} {_pb['input']}")
                        yield PassbackBlock(block=_pb, index=idx)
                    if idx in active_tools:
                        tdata = active_tools.pop(idx)
                        try:
                            parsed = json.loads(tdata["partial_json"]) if tdata["partial_json"] else {}
                        except json.JSONDecodeError:
                            parsed = {}
                        yield ToolUseEnd(
                            id=tdata["id"],
                            name=tdata["name"],
                            input=parsed,
                            index=idx,
                        )

                elif event.type == "message_stop":
                    yield StreamEnd(
                        stop_reason=final_stop_reason,
                        stop_category=final_stop_category,
                        stop_explanation=final_stop_explanation,
                    )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def measure_baseline_tokens(
        self,
        system_text: str,
        tools: List[Dict[str, Any]],
    ) -> Optional[int]:
        """Framework-overhead baseline through the count_tokens pre-flight.

        Delegates to ``_estimate_request_tokens`` so subclasses that lack a
        counting endpoint (BedrockMantleProvider) get their heuristic for free.
        """
        kwargs: Dict[str, Any] = {
            "model": self.model_id,
            "messages": [{"role": "user", "content": "Hello"}],
        }
        if system_text:
            kwargs["system"] = system_text
        if tools:
            kwargs["tools"] = tools
        return self._estimate_request_tokens(kwargs)

    def _estimate_request_tokens(self, request_kwargs: Dict[str, Any]) -> int:
        """Estimate total tokens for a request.

        Tries the Anthropic count_tokens API first (accurate), falls back to
        a character-based heuristic if the API call fails.
        """
        # --- Attempt 1: use Anthropic's count_tokens endpoint (accurate) ---
        try:
            import anthropic as _anthropic
            # A sync client for the one call; bounded so a hung count falls
            # back to the heuristic instead of holding the turn.
            sync_client = _anthropic.Anthropic(
                api_key=self.client.api_key,
                timeout=_COUNT_TOKENS_TIMEOUT_S, max_retries=0)
            count_kwargs = {
                "model": request_kwargs["model"],
                "messages": request_kwargs["messages"],
            }
            if "system" in request_kwargs:
                count_kwargs["system"] = request_kwargs["system"]
            if "tools" in request_kwargs:
                count_kwargs["tools"] = request_kwargs["tools"]
            if "thinking" in request_kwargs:
                count_kwargs["thinking"] = request_kwargs["thinking"]

            resp = sync_client.messages.count_tokens(**count_kwargs)
            token_count = resp.input_tokens
            logger.info(f"AnthropicDirectProvider: count_tokens API returned {token_count:,} tokens")
            return token_count
        except Exception as e:
            logger.warning(f"AnthropicDirectProvider: count_tokens API failed ({e}), using heuristic")

        # --- Attempt 2: character-based heuristic (fallback) ---
        return self._heuristic_request_tokens(request_kwargs)

    def _heuristic_request_tokens(self, request_kwargs: Dict[str, Any]) -> int:
        """Character-based estimate of a request's input tokens; no network."""
        from app.utils.token_calibrator import payload_text_chars
        messages = request_kwargs.get("messages", [])
        # Text wherever it occurs, tool_result content included.
        total_chars = payload_text_chars(request_kwargs.get("system"), messages)
        image_tokens = 0
        for msg in messages:
            content = msg.get("content", "")
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                if "input" in block:
                    total_chars += len(json.dumps(block.get("input", {})))
                if block.get("type") == "image":
                    image_tokens += 1600  # the per-image cap
        tools = request_kwargs.get("tools", [])
        if tools:
            # Anthropic's internal tool formatting adds ~2.5-3x overhead vs raw JSON
            total_chars += int(len(json.dumps(tools)) * 2.5)
        return int(total_chars / 3.5) + image_tokens

    def _check_context_limit(self, request_kwargs: Dict[str, Any]) -> Optional[ErrorEvent]:
        """Return an ErrorEvent if the estimated tokens exceed the model's limit."""
        model_limit = self.model_config.get("token_limit", 200000)
        # Leave headroom for output tokens
        max_output = request_kwargs.get("max_tokens", 16384)
        effective_limit = model_limit - max_output

        # A request that is clearly small is not counted: the count is a
        # second upload of the whole request, once per model call, and the
        # stream's own usage event reports the exact figure afterwards.
        rough = self._heuristic_request_tokens(request_kwargs)
        if rough <= effective_limit * _PREFLIGHT_COUNT_FRACTION:
            logger.debug(f"AnthropicDirectProvider: pre-flight skipped, ~{rough:,} tokens "
                         f"(limit: {effective_limit:,})")
            return None
        estimated = self._estimate_request_tokens(request_kwargs)

        if estimated > effective_limit:
            msg = (
                f"Estimated input size ({estimated:,} tokens) exceeds the model's "
                f"effective limit ({effective_limit:,} tokens = {model_limit:,} context "
                f"- {max_output:,} output). Try reducing the number of files in context "
                f"or the number of MCP tools loaded."
            )
            logger.error(f"AnthropicDirectProvider: {msg}")
            return ErrorEvent(message=msg, error_type=ErrorType.CONTEXT_LIMIT, retryable=False)
        
        logger.debug(f"AnthropicDirectProvider: pre-flight estimate {estimated:,} tokens "
                      f"(limit: {effective_limit:,})")
        return None

    @staticmethod
    def _classify_error(error_str: str) -> ErrorType:
        # Strip the server-generated request_id before ANY substring test.
        # It is opaque random alphanumerics and can itself contain "429" /
        # "rate" / "too many", silently misclassifying any error as THROTTLE
        # — unreproducibly, since the id differs per request. See
        # app/providers/error_scrub.py.
        error_str = scrub_request_id(error_str)
        lowered = error_str.lower()
        # Genuine AWS credential expiry, checked BEFORE the signature-expiry
        # branch below because the two are opposite outcomes from adjacent
        # wording. An expired SIGNATURE is repaired by re-signing on retry;
        # an expired TOKEN cannot be, so retrying it four times only delays
        # the honest answer and hides the action the user must take. AUTH
        # routes to the credential-help template, which here is correct.
        if ("expiredtoken" in lowered or "invalidclienttokenid" in lowered
                or "security token included in the request is expired" in lowered
                or "the security token included in the request is invalid" in lowered):
            return ErrorType.AUTH
        # SigV4 signature expiry. The request carried a valid X-Amz-Date, but
        # more than AWS's 5-minute window elapsed before the server evaluated
        # it ("Signature expired: <signed> is now earlier than <now - 5 min>").
        # Observed live on bedrock-mantle at iteration 5 with a 1.27 MB body
        # and a 10m14s sign-to-validate gap.
        #
        # Retrying is not merely safe here but SUFFICIENT: signing happens
        # per-attempt inside _AsyncSigV4Transport.handle_async_request, so the
        # next attempt stamps a fresh timestamp. The 401 also arrives before
        # any content is yielded, so the duplicate-producing-retry guard above
        # does not fire.
        #
        # Deliberately NOT ErrorType.AUTH: the credentials are valid, and AUTH
        # is both non-retryable AND rewritten into the "run mwinit" credential
        # help template by the orchestrator, pointing the user at the wrong
        # problem. Checked FIRST because the message embeds a random
        # request_id, which could otherwise collide with the "429"/"rate"
        # substrings below. "SignatureDoesNotMatch" is excluded on purpose --
        # that is a wrong secret key, which no retry can repair.
        if ("signature expired" in lowered or "requestexpired" in lowered
                or "requesttimetooskewed" in lowered):
            return ErrorType.READ_TIMEOUT
        if "rate" in lowered or "429" in error_str or "too many" in lowered:
            return ErrorType.THROTTLE
        if "overloaded" in lowered or "529" in error_str:
            return ErrorType.OVERLOADED
        # Transient mid-stream connection drops (httpx RemoteProtocolError /
        # ChunkedEncodingError). Observed live on bedrock-mantle/fable-5:
        # "peer closed connection without sending complete message body
        # (incomplete chunked read)" — the gateway dropped the socket mid
        # stream. This matched none of the substrings below, fell to UNKNOWN,
        # and was surfaced as a fatal non-retryable error. It is transient, so
        # classify as READ_TIMEOUT (already in every provider's retryable set).
        if ("peer closed connection" in lowered or "incomplete chunked read" in lowered
                or "connection reset" in lowered or "connection aborted" in lowered
                or "server disconnected" in lowered or "remoteprotocolerror" in lowered
                or "ended prematurely" in lowered or "protocolerror" in lowered):
            return ErrorType.READ_TIMEOUT
        if "timeout" in lowered:
            return ErrorType.READ_TIMEOUT
        # Transient Anthropic HTTP 500 api_error. Observed live on
        # bedrock-mantle/fable-5, twice:
        #   "Error code: 500 - {...'type': 'api_error', 'message':
        #    'The server had an error while processing your request...'}"
        #   "{...'type': 'api_error', 'message': 'Internal server error'}"
        # Anthropic documents 500 api_error as a transient server fault that
        # should be retried with backoff. It matched nothing above, fell to
        # UNKNOWN, and ended the stream as fatal. Classify as READ_TIMEOUT
        # (already retryable). NOTE: deliberately NOT ErrorType.SERVER_ERROR,
        # which is reserved as non-retryable for Bedrock's persistent
        # InternalServerException ("internalserverexception", no spaces — so
        # it does not collide with the spaced phrase matched here).
        if ("api_error" in lowered or "internal server error" in lowered
                or "the server had an error" in lowered):
            return ErrorType.READ_TIMEOUT
        if "prompt is too long" in lowered or "too large" in lowered:
            return ErrorType.CONTEXT_LIMIT
        return ErrorType.UNKNOWN
