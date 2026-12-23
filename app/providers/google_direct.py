"""
Google Direct LLM Provider — streams responses via the google-genai SDK.

Translates the normalized LLMProvider interface (OpenAI-format messages,
StreamEvent output) into Google Gemini's generate_content_stream API.
"""

from __future__ import annotations

import asyncio
import base64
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
    ThinkingDelta,
    ToolUseEnd,
    ToolUseInput,
    ToolUseStart,
    UsageEvent,
)
from app.utils.logging_utils import get_mode_aware_logger

logger = get_mode_aware_logger(__name__)


# JSON Schema keys that Google Gemini's FunctionDeclaration rejects outright.
# Some (e.g. additionalProperties) are accepted by the Pydantic Schema model
# but rejected by the REST API, producing a 400 with Unknown name errors.
# Others (e.g. exclusiveMinimum) are rejected by Pydantic itself.
# Stripping must happen at every nesting depth.
_GEMINI_STRIP_KEYS = frozenset({
    "additionalProperties", "additional_properties",
    "exclusiveMinimum", "exclusiveMaximum",
    "examples",  # Google accepts singular 'example' only
    "const", "patternProperties", "not", "oneOf", "allOf",
    "$schema", "$defs", "$ref", "$comment",
    "readOnly", "writeOnly",
    "contentEncoding", "contentMediaType",
    "dependencies", "dependentSchemas", "dependentRequired",
    "if", "then", "else",
    "uniqueItems", "propertyNames",
    "unevaluatedProperties", "unevaluatedItems",
    "title",
})

# camelCase -> snake_case rename for keys Google accepts under a different name.
_GEMINI_KEY_RENAMES = {
    "minLength": "min_length",
    "maxLength": "max_length",
    "minItems": "min_items",
    "maxItems": "max_items",
    "minProperties": "min_properties",
    "maxProperties": "max_properties",
    "anyOf": "any_of",
    "propertyOrdering": "property_ordering",
}


def _sanitize_schema_for_gemini(schema: Any) -> Any:
    """Recursively prune and normalize a JSON Schema for Google Gemini.

    Gemini's FunctionDeclaration.parameters accepts a strict subset of
    OpenAPI 3.0 schema. This sanitizer:
      - strips keys Gemini rejects (draft-7+ additions, $-prefixed meta, etc.)
      - renames camelCase keys Google accepts under snake_case names
      - coerces enum values to strings (Gemini requires list[str])
      - normalizes type:[A,null] unions to a single type + nullable:true
      - recurses into properties/items/any_of so nested violations are fixed
    """
    if isinstance(schema, list):
        return [_sanitize_schema_for_gemini(item) for item in schema]
    if not isinstance(schema, dict):
        return schema

    cleaned: Dict[str, Any] = {}
    for key, value in schema.items():
        if key in _GEMINI_STRIP_KEYS or key.startswith("$"):
            continue
        out_key = _GEMINI_KEY_RENAMES.get(key, key)
        cleaned[out_key] = value

    # Normalize type unions: Gemini has no multi-type; pick a concrete type
    # and promote 'null' (if present) into nullable:true.
    t = cleaned.get("type")
    if isinstance(t, list):
        non_null = [x for x in t if x != "null"]
        if "null" in t:
            cleaned["nullable"] = True
        cleaned["type"] = non_null[0] if non_null else "string"

    # Gemini restricts `enum` to STRING type fields. If an enum is present,
    # force the type to string and stringify the values — otherwise the REST
    # layer rejects the whole request with
    # "only allowed for STRING type" even when the values themselves are fine.
    # Empty-string members are stripped: Gemini rejects an empty enum value
    # outright ("enum[N]: cannot be empty"), though other providers accept it.
    if isinstance(cleaned.get("enum"), list):
        vals = [str(v) for v in cleaned["enum"] if v is not None and str(v) != ""]
        if vals:
            cleaned["enum"] = vals
            cleaned["type"] = "string"
        else:
            cleaned.pop("enum", None)

    # Recurse into sub-schemas.
    if isinstance(cleaned.get("properties"), dict):
        cleaned["properties"] = {
            k: _sanitize_schema_for_gemini(v)
            for k, v in cleaned["properties"].items()
        }
    if "items" in cleaned:
        cleaned["items"] = _sanitize_schema_for_gemini(cleaned["items"])
    if isinstance(cleaned.get("any_of"), list):
        cleaned["any_of"] = [_sanitize_schema_for_gemini(s) for s in cleaned["any_of"]]

    # Reconcile `required` against the (now-recursed) properties. Gemini
    # rejects a required entry that names an undefined property
    # ("required[N]: property is not defined"); this happens when a tool
    # over-declares required or a property was stripped above. Prune to the
    # names actually present, and drop an empty/orphaned required list.
    if isinstance(cleaned.get("required"), list):
        props = cleaned.get("properties")
        if isinstance(props, dict):
            cleaned["required"] = [r for r in cleaned["required"] if r in props]
        else:
            cleaned["required"] = []
        if not cleaned["required"]:
            cleaned.pop("required", None)

    return cleaned


# Module-level client cache. google.genai.Client owns an aiohttp.ClientSession
# bound to the event loop it was first used on. When StreamingToolExecutor
# constructs a fresh provider per turn (or the wrapper path calls asyncio.run
# which creates a new loop each invocation), each client's finalizer eventually
# fires against a loop that has since been torn down, producing the noisy
# "got Future attached to a different loop" traceback at shutdown.
#
# Reusing a single Client per api_key across the process eliminates the leak.
# The Client is stateless w.r.t. requests so reuse is safe.
_CLIENT_CACHE: Dict[str, Any] = {}


def _get_or_create_client(genai_module, api_key: Optional[str]):
    """Return a process-wide cached genai.Client for this api_key."""
    cache_key = api_key or "__default__"
    client = _CLIENT_CACHE.get(cache_key)
    if client is None:
        client = genai_module.Client(api_key=api_key) if api_key else genai_module.Client()
        _CLIENT_CACHE[cache_key] = client
    return client


class GoogleDirectProvider(LLMProvider):
    """Streams Gemini responses via the Google GenAI SDK.

    Implements the LLMProvider interface so the StreamingToolExecutor handles
    all tool orchestration — builtin tools (file_read, file_list, etc.) are
    dispatched through tool_execution.py rather than going to mcp_manager
    directly, fixing the "tool not found in any connected server" bug.
    """

    def __init__(
        self,
        model_id: str,
        model_config: Dict[str, Any],
        api_key: Optional[str] = None,
        thinking_level: Optional[str] = None,
    ):
        self.model_id = model_id
        self.model_config = model_config
        self.thinking_level = thinking_level
        # Maps synthetic tool_use_id -> actual function name so
        # build_tool_result_message can reconstruct FunctionResponse.name.
        self._tool_call_counter = 0
        self._tool_id_to_name: Dict[str, str] = {}
        # Map tool_use_id -> thought_signature bytes (Gemini 3+ requirement).
        # Gemini returns an opaque per-turn signature on the Part that carries
        # a functionCall; it MUST be echoed back on the same Part in the next
        # request or the API rejects with 400 "missing a thought_signature".
        # Missing for older (2.x) models; we only echo back when present.
        self._tool_id_to_signature: Dict[str, bytes] = {}

        try:
            from google import genai
            from google.genai import types as gtypes
            self._genai = genai
            self._types = gtypes
        except ImportError:
            raise ImportError(
                "The 'google-genai' package is required for the Google endpoint. "
                "Install it with: pip install google-genai"
            )

        resolved_key = api_key or os.getenv("GOOGLE_API_KEY")
        self.client = _get_or_create_client(self._genai, resolved_key)
        logger.info(f"GoogleDirectProvider: model={model_id}")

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
        try:
            contents, gen_config = self._build_request(messages, system_content, tools, config)
        except Exception as e:
            yield ErrorEvent(
                message=f"GoogleDirectProvider: request build failed: {e}",
                error_type=ErrorType.UNKNOWN,
            )
            return

        max_retries = 3
        # True-doubling throttle backoff, 5s floor: 5, 10, 20, 40.
        # (Previously 2*(2**attempt) undershot at low n — 2s, 4s, 8s —
        # barely more than linear before it caught up.)
        base_delay = 5
        for attempt in range(max_retries + 1):
            content_yielded = False
            tool_use_started = False
            resumable = False  # see ErrorEvent.resumable
            try:
                async for event in self._do_stream(contents, gen_config):
                    if isinstance(event, (TextDelta, ThinkingDelta, ToolUseStart)):
                        content_yielded = True
                    if isinstance(event, ToolUseStart):
                        tool_use_started = True
                    yield event
                return
            except Exception as e:
                error_str = str(e)
                classified = self._classify_error(error_str)
                retryable = classified in (
                    ErrorType.THROTTLE, ErrorType.OVERLOADED, ErrorType.READ_TIMEOUT
                )
                # A from-scratch retry after content has already been
                # yielded APPENDS the retry's full response to the partial
                # text the consumer accumulated — producing duplicated
                # message corruption. Once content is out, fail loudly;
                # ErrorEvent is handled cleanly downstream.
                if retryable and content_yielded:
                    logger.warning(
                        f"GoogleDirectProvider: {classified.name} mid-stream after "
                        f"content was yielded — refusing duplicate-producing retry"
                    )
                    retryable = False
                    # Recoverable one layer up (see ErrorEvent.resumable).
                    resumable = not tool_use_started
                if retryable and attempt < max_retries:
                    delay = base_delay * (2 ** attempt)
                    logger.warning(
                        f"GoogleDirectProvider: {classified.name} retry "
                        f"{attempt + 1}/{max_retries} in {delay}s"
                    )
                    await asyncio.sleep(delay)
                    continue
                yield ErrorEvent(message=error_str, error_type=classified,
                                 retryable=False, resumable=resumable)
                return

    def build_assistant_message(
        self,
        text: str,
        tool_uses: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Build a Google-format model turn for conversation history."""
        parts = []
        if text.strip():
            parts.append({"text": text.rstrip()})
        for tu in tool_uses:
            fc_part: Dict[str, Any] = {
                "_function_call": {
                    "name": tu["name"],
                    "args": tu.get("input", {}),
                    "_id": tu["id"],
                }
            }
            # Echo back the thought_signature captured during streaming so
            # Gemini 3+ accepts the follow-up turn.
            sig = self._tool_id_to_signature.get(tu["id"])
            if sig:
                fc_part["_thought_signature"] = sig
            parts.append(fc_part)
        return {"role": "model", "parts": parts, "_google_native": True}

    def build_tool_result_message(
        self,
        tool_results: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Build a Google-format function-response turn for conversation history."""
        parts = []
        for tr in tool_results:
            tool_id = tr.get("tool_use_id", "")
            # Recover the original function name from the id->name map built
            # during streaming; fall back to the id itself if not found.
            fn_name = self._tool_id_to_name.get(tool_id, tool_id)
            content = tr["content"]
            image_parts: List[Dict[str, str]] = []
            if isinstance(content, list):
                text_parts: List[str] = []
                for blk in content:
                    if isinstance(blk, str):
                        text_parts.append(blk)
                    elif isinstance(blk, dict):
                        btype = blk.get("type")
                        if btype == "text":
                            text_parts.append(blk.get("text", ""))
                        elif btype == "image":
                            src = blk.get("source", {})
                            if src.get("type") == "base64" and src.get("data"):
                                image_parts.append({
                                    "mime_type": src.get("media_type", "image/png"),
                                    "data": src["data"],
                                })
                        elif btype == "image_url":
                            url = blk.get("image_url", {}).get("url", "")
                            if url.startswith("data:") and "," in url:
                                header, data = url.split(",", 1)
                                mime = header.split(":")[1].split(";")[0]
                                image_parts.append({"mime_type": mime, "data": data})
                content = "\n".join(text_parts)
            elif not isinstance(content, str):
                content = json.dumps(content)
            fr_entry: Dict[str, Any] = {
                "name": fn_name,
                "response": {"content": content},
            }
            if image_parts:
                fr_entry["parts"] = image_parts
                fr_entry["_tool_use_id"] = tool_id
            parts.append({"_function_response": fr_entry})
        return {"role": "user", "parts": parts, "_google_native": True}

    def supports_feature(self, feature_name: str) -> bool:
        if feature_name == "image_tool_results":
            return True
        if feature_name == "thinking":
            return bool(
                self.thinking_level or (self.model_config or {}).get("supports_thinking")
            )
        return False

    def measure_baseline_tokens(
        self,
        system_text: str,
        tools: List[Dict[str, Any]],
    ) -> Optional[int]:
        """Measure system prompt + tool-schema tokens via Gemini's count_tokens API."""
        try:
            types = self._types
            cfg_kwargs: Dict[str, Any] = {}
            if system_text:
                cfg_kwargs["system_instruction"] = system_text
            if tools:
                declarations = self._convert_tools(tools)
                if declarations:
                    cfg_kwargs["tools"] = [types.Tool(function_declarations=declarations)]
            resp = self.client.models.count_tokens(
                model=self.model_id,
                contents="Hello",
                config=types.CountTokensConfig(**cfg_kwargs) if cfg_kwargs else None,
            )
            total = getattr(resp, "total_tokens", None)
            return int(total) if total is not None and int(total) > 0 else None
        except Exception as e:
            logger.debug(f"GoogleDirectProvider: count_tokens baseline probe failed: {e}")
            return None

    @property
    def provider_name(self) -> str:
        return "google"

    # ------------------------------------------------------------------
    # Internal: request building
    # ------------------------------------------------------------------

    def _build_request(
        self,
        messages: List[Dict[str, Any]],
        system_content: Optional[str],
        tools: List[Dict[str, Any]],
        config: ProviderConfig,
    ):
        types = self._types
        contents = self._convert_messages(messages)

        gen_config_params: Dict[str, Any] = {
            "temperature": config.temperature if config.temperature is not None else 0.3,
            "max_output_tokens": config.max_output_tokens,
            "safety_settings": [
                types.SafetySetting(
                    category=cat,
                    threshold=types.HarmBlockThreshold.BLOCK_NONE,
                )
                for cat in [
                    types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
                    types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
                    types.HarmCategory.HARM_CATEGORY_HARASSMENT,
                    types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
                ]
            ],
        }

        if system_content:
            gen_config_params["system_instruction"] = system_content

        # thinking_level applies to Gemini 3 and later (and "thinking" variants);
        # include_thoughts decides whether thought summaries stream back as
        # ThinkingDelta and follows the user's display tier ("quiet" -> off).
        # Gemini cannot disable thinking, so the tier is honoured whenever the
        # model reasons at all, not only when a level is configured.
        thinking_kwargs: Dict[str, Any] = {}
        mid = self.model_id.lower()
        # The family names the API surface: gemini-helium carries no
        # generation in its id but takes thinking_level like the rest.
        _valid_levels = {"MINIMAL", "LOW", "MEDIUM", "HIGH"}
        _level_aliases = {"XHIGH": "HIGH", "MAX": "HIGH"}
        req_effort = (config.thinking.effort or "").strip().upper() if config.thinking is not None else ""
        req_effort = _level_aliases.get(req_effort, req_effort)
        fallback_level = self.thinking_level.strip().upper() if self.thinking_level else ""
        effective_level = req_effort if req_effort in _valid_levels else fallback_level
        if effective_level and (
            "gemini-3" in mid or "gemini-4" in mid or "thinking" in mid
            or (self.model_config or {}).get("family") == "gemini-3"
        ):
            thinking_kwargs["thinking_level"] = effective_level
        if config.thinking is not None and (
            thinking_kwargs or self.model_config.get("supports_thinking")
        ):
            from app.utils.thinking_options import gemini_include_thoughts
            thinking_kwargs["include_thoughts"] = gemini_include_thoughts(config.thinking.display)
        if thinking_kwargs:
            gen_config_params["thinking_config"] = types.ThinkingConfig(**thinking_kwargs)

        if tools and not config.suppress_tools:
            declarations = self._convert_tools(tools)
            if declarations:
                google_tool = types.Tool(function_declarations=declarations)
                fc_mode = (
                    types.FunctionCallingConfigMode.NONE
                    if config.tool_choice == "none"
                    else types.FunctionCallingConfigMode.AUTO
                )
                gen_config_params["tool_config"] = types.ToolConfig(
                    function_calling_config=types.FunctionCallingConfig(
                        mode=fc_mode
                    )
                )
                gen_config = types.GenerateContentConfig(**gen_config_params)
                gen_config.tools = [google_tool]
                return contents, gen_config

        return contents, types.GenerateContentConfig(**gen_config_params)

    def _convert_messages(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Convert OpenAI-format + Google-native messages to Google contents list."""
        types = self._types
        contents = []
        for msg in messages:
            role = msg.get("role", "user")
            if msg.get("_google_native"):
                parts = []
                for p in msg.get("parts", []):
                    if "_function_call" in p:
                        fc = p["_function_call"]
                        part_kwargs: Dict[str, Any] = {
                            "function_call": types.FunctionCall(
                                name=fc["name"],
                                args=fc.get("args", {}),
                            )
                        }
                        # Attach thought_signature if we captured one during
                        # the originating turn (Gemini 3+ requirement).
                        if p.get("_thought_signature"):
                            part_kwargs["thought_signature"] = p["_thought_signature"]
                        parts.append(types.Part(**part_kwargs))
                    elif "_function_response" in p:
                        fr = p["_function_response"]
                        fr_kwargs: Dict[str, Any] = {
                            "name": fr["name"],
                            "response": fr.get("response", {}),
                        }
                        if fr.get("parts"):
                            fr_parts = []
                            for ip in fr["parts"]:
                                raw_data = ip.get("data", "")
                                blob_bytes = (
                                    base64.b64decode(raw_data)
                                    if isinstance(raw_data, str)
                                    else raw_data
                                )
                                fr_parts.append(types.FunctionResponsePart(
                                    inline_data=types.FunctionResponseBlob(
                                        mime_type=ip.get("mime_type", "image/png"),
                                        data=blob_bytes,
                                    )
                                ))
                            fr_kwargs["parts"] = fr_parts
                        parts.append(types.Part(
                            function_response=types.FunctionResponse(**fr_kwargs)
                        ))
                    elif "text" in p:
                        parts.append({"text": p["text"]})
                    else:
                        parts.append(p)
                google_role = "model" if role == "model" else "user"
                if parts:
                    contents.append({"role": google_role, "parts": parts})
            else:
                content = msg.get("content", "")
                google_role = "model" if role == "assistant" else "user"
                if isinstance(content, str):
                    if content.strip():
                        contents.append({"role": google_role, "parts": [{"text": content}]})
                elif isinstance(content, list):
                    parts = self._convert_content_blocks(content)
                    if parts:
                        contents.append({"role": google_role, "parts": parts})
        return contents

    def _convert_content_blocks(self, blocks: List[Any]) -> List[Any]:
        """Convert Anthropic/OpenAI multimodal content blocks to Google parts."""
        parts = []
        for block in blocks:
            if isinstance(block, str):
                parts.append({"text": block})
            elif isinstance(block, dict):
                btype = block.get("type")
                if btype == "text":
                    parts.append({"text": block.get("text", "")})
                elif btype == "image":
                    src = block.get("source", {})
                    if src.get("type") == "base64":
                        parts.append({"inline_data": {
                            "mime_type": src.get("media_type", "image/jpeg"),
                            "data": src.get("data", ""),
                        }})
                elif btype == "image_url":
                    url = block.get("image_url", {}).get("url", "")
                    if url.startswith("data:"):
                        header, data = url.split(",", 1)
                        mime = header.split(":")[1].split(";")[0]
                        parts.append({"inline_data": {"mime_type": mime, "data": data}})
                elif "text" in block:
                    parts.append({"text": block["text"]})
        return parts

    def _convert_tools(self, tools: List[Dict[str, Any]]):
        """Convert bedrock-format tool dicts to Google FunctionDeclaration list."""
        types = self._types
        declarations = []
        for tool in tools:
            name = tool.get("name", "")
            description = tool.get("description", "")
            schema = tool.get("input_schema", {})
            if not isinstance(schema, dict):
                schema = {}
            schema = _sanitize_schema_for_gemini(schema)
            try:
                declarations.append(types.FunctionDeclaration(
                    name=name,
                    description=description,
                    parameters=schema if schema else {"type": "object", "properties": {}},
                ))
            except Exception as e:
                logger.warning(f"GoogleDirectProvider: skipping tool '{name}': {e}")
        return declarations

    # ------------------------------------------------------------------
    # Internal: stream parsing
    # ------------------------------------------------------------------

    async def _do_stream(
        self,
        contents,
        gen_config,
    ) -> AsyncGenerator[StreamEvent, None]:
        response = await self.client.aio.models.generate_content_stream(
            model=self.model_id,
            contents=contents,
            config=gen_config,
        )

        last_usage = None
        last_finish_reason = None
        had_tool_calls = False
        # Carry any thought_signature seen on a thought/text part forward to the
        # next function_call part in the same stream.  Gemini thinking models may
        # place the signature on the preceding thought Part rather than directly
        # on the functionCall Part; we must echo it back on the functionCall Part
        # or the API rejects the follow-up request with 400.
        pending_thought_signature: Optional[bytes] = None
        async for chunk in response:
            # Gemini attaches usage_metadata to chunks (typically the last).
            # Keep the most recent one and emit a single UsageEvent at the end
            # so streaming_tool_executor's cumulative tracker doesn't warn
            # "No usage metrics captured" every turn.
            um = getattr(chunk, "usage_metadata", None)
            if um is not None:
                last_usage = um
            candidates = getattr(chunk, "candidates", None)
            if isinstance(candidates, (list, tuple)) and candidates:
                fr = getattr(candidates[0], "finish_reason", None)
                if fr is not None:
                    last_finish_reason = fr
            if not chunk.parts:
                continue
            for part in chunk.parts:
                # Eagerly capture any thought_signature present on this Part,
                # regardless of whether it is a thought, text, or function_call
                # Part.  This handles the case where the signature rides on the
                # thinking Part that precedes the functionCall Part.
                part_sig = getattr(part, "thought_signature", None)
                if part_sig:
                    pending_thought_signature = part_sig
                is_thought_part = bool(getattr(part, "thought", None))
                if part.text and not is_thought_part:
                    yield TextDelta(content=part.text)
                if is_thought_part and part.text:
                    yield ThinkingDelta(content=part.text)
                if hasattr(part, "function_call") and part.function_call:
                    fc = part.function_call
                    tool_index = self._tool_call_counter
                    tool_id = f"google_tool_{tool_index}"
                    self._tool_call_counter += 1
                    had_tool_calls = True
                    args = dict(fc.args) if hasattr(fc, "args") and fc.args else {}
                    self._tool_id_to_name[tool_id] = fc.name
                    # Use the signature from this Part directly if available;
                    # otherwise fall back to any signature accumulated from a
                    # preceding Part in the same stream (thought-before-FC pattern).
                    # For parallel function calls, only the first FC has a signature
                    # per the Gemini API contract — reset after consuming it.
                    effective_sig = part_sig or pending_thought_signature
                    if effective_sig:
                        self._tool_id_to_signature[tool_id] = effective_sig
                        pending_thought_signature = None  # consumed
                    ev_index = tool_index + 1
                    yield ToolUseStart(id=tool_id, name=fc.name, index=ev_index)
                    if args:
                        yield ToolUseInput(
                            partial_json=json.dumps(args),
                            index=ev_index,
                        )
                    yield ToolUseEnd(id=tool_id, name=fc.name, input=args, index=ev_index)

        if last_usage is not None:
            # Gemini's prompt_token_count already includes cached tokens, so
            # subtract cached to match other providers' "fresh input" semantics.
            def _as_int(v):
                try:
                    return int(v) if v is not None else 0
                except (TypeError, ValueError):
                    return 0
            prompt = _as_int(getattr(last_usage, "prompt_token_count", 0))
            cached = _as_int(getattr(last_usage, "cached_content_token_count", 0))
            candidates_out = _as_int(getattr(last_usage, "candidates_token_count", 0))
            thoughts = _as_int(getattr(last_usage, "thoughts_token_count", 0))
            yield UsageEvent(
                input_tokens=max(0, prompt - cached),
                output_tokens=candidates_out + thoughts,
                cache_read_tokens=cached,
                cache_write_tokens=0,  # Gemini implicit caching has no write counter
                thinking_tokens=thoughts,
            )

        stop_reason = self._map_finish_reason(last_finish_reason, had_tool_calls)
        yield StreamEnd(stop_reason=stop_reason)

    @staticmethod
    def _map_finish_reason(finish_reason: Any, had_tool_calls: bool) -> str:
        name = getattr(finish_reason, "name", None) or (
            str(finish_reason) if finish_reason is not None else ""
        )
        name = name.upper()
        if "MAX_TOKENS" in name:
            return "max_tokens"
        if any(k in name for k in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION")):
            return "refusal"
        if had_tool_calls:
            return "tool_use"
        return "end_turn"

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _classify_error(error_str: str) -> ErrorType:
        lowered = error_str.lower()
        if "429" in error_str or "resource exhausted" in lowered or "quota" in lowered:
            return ErrorType.THROTTLE
        if "503" in error_str or "overloaded" in lowered or "unavailable" in lowered:
            return ErrorType.OVERLOADED
        if "timeout" in lowered:
            return ErrorType.READ_TIMEOUT
        if "context" in lowered and ("too long" in lowered or "too large" in lowered):
            return ErrorType.CONTEXT_LIMIT
        return ErrorType.UNKNOWN
