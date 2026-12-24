#!/usr/bin/env python3
import asyncio
import json
import boto3
import logging
import re
import os
import threading
import time
from botocore.config import Config as BotoConfig
from dataclasses import dataclass
from typing import Dict, Any, List, AsyncGenerator, Optional
from app.utils.logging_utils import get_mode_aware_logger
# Module level on purpose: when the install dir is pruned under a running
# server, a lazy import inside the error handler would itself fail.
from app.utils.install_integrity import missing_install_message
# Same reason: the non-retryable ErrorEvent branch below runs exactly when
# a pruned install has broken TLS, and a lazy import there masked the fault.
from app.utils.provider_error_chunks import build_provider_error_chunk
from app.providers.base import ErrorType, ProviderStreamError
from app.utils.infra_errors import is_connection_drop_text, is_provider_timeout_text
# How long a turn keeps retrying, with backoff, when the connection to the
# model endpoint cannot be made or is dropped.  Per fault episode: a
# completed call starts a new one.  Other retryable faults keep the
# attempt-count budget (throttle_state['max_retries']).
CONNECTION_RETRY_SECONDS = 900
CONNECTION_RETRY_MAX_DELAY = 30
from app.config.env_registry import ziya_env
from app.utils.sanitizer_util import sanitize_message_content
from app.hallucination import scannable_line_indices
from app.utils.research_offer import (
    RESEARCH_OFFER_CONTINUE_NOTE, RESEARCH_OFFER_STALL_CAP,
    judge_research_offer, looks_like_research_offer,
)
from app.utils.research_gate import GateState, at_turn_end as research_gate_at_turn_end
logger = get_mode_aware_logger(__name__)

# Global usage tracker for telemetry
_global_usage_tracker = None
_usage_tracker_lock = threading.Lock()

@dataclass
class IterationUsage:
    """Tracks token usage for a single iteration."""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    was_throttled: bool = False
    timestamp: float = 0.0
    
    @property
    def cache_hit_rate(self) -> float:
        """Calculate cache hit rate."""
        total_input = self.input_tokens + self.cache_read_tokens
        if total_input == 0:
            return 0.0
        return self.cache_read_tokens / total_input
    
    @property
    def cache_efficiency(self) -> str:
        """Human-readable cache efficiency."""
        return f"{self.cache_hit_rate * 100:.1f}% cached"

class GlobalUsageTracker:
    """Thread-safe global tracker for token usage across all conversations."""
    
    def __init__(self):
        self.conversation_usages: Dict[str, List['IterationUsage']] = {}
        self.lock = threading.Lock()
    
    def record_usage(self, conversation_id: str, usage: 'IterationUsage'):
        """Record usage for a conversation."""
        with self.lock:
            if conversation_id not in self.conversation_usages:
                self.conversation_usages[conversation_id] = []
            
            # Add timestamp
            usage.timestamp = time.time()
            self.conversation_usages[conversation_id].append(usage)
            
            # Cap per-conversation list to prevent unbounded growth
            if len(self.conversation_usages[conversation_id]) > 500:
                self.conversation_usages[conversation_id] = self.conversation_usages[conversation_id][-500:]
            
            # Cleanup old conversations (keep last 100)
            if len(self.conversation_usages) > 100:
                # Remove oldest conversation
                oldest_conv = min(
                    self.conversation_usages.items(),
                    key=lambda x: x[1][0].timestamp if x[1] else 0
                )
                del self.conversation_usages[oldest_conv[0]]
    
    def get_conversation_usages(self, conversation_id: str) -> List['IterationUsage']:
        """Get all usage records for a conversation."""
        with self.lock:
            return self.conversation_usages.get(conversation_id, []).copy()
    
    def get_all_conversations(self) -> Dict[str, List['IterationUsage']]:
        """Get all conversation usage data."""
        with self.lock:
            return self.conversation_usages.copy()

def get_global_usage_tracker() -> GlobalUsageTracker:
    """Get or create the global usage tracker singleton."""
    global _global_usage_tracker
    with _usage_tracker_lock:
        if _global_usage_tracker is None:
            _global_usage_tracker = GlobalUsageTracker()
        return _global_usage_tracker

# String spellings a model may use for a JSON boolean. Anything outside both
# sets is left as-is so the tool (or its schema validator) reports it, rather
# than being silently read as False.
_TRUE_STRINGS = frozenset({'true', '1', 'yes', 'y', 'on'})
_FALSE_STRINGS = frozenset({'false', '0', 'no', 'n', 'off'})


def _schema_expected_type(prop: dict) -> Optional[str]:
    """The single non-null JSON type a property schema declares, or None.

    Handles ``"type": "integer"``, ``"type": ["integer", "null"]`` and the
    ``anyOf: [{type: X}, {type: null}]`` form Pydantic emits for Optional
    fields. A genuine union of two concrete types yields None: there is no
    one right coercion to apply.
    """
    t = prop.get('type')
    if isinstance(t, str):
        return t
    members: list = []
    if isinstance(t, list):
        members = [m for m in t if isinstance(m, str) and m != 'null']
    elif isinstance(prop.get('anyOf'), list):
        members = [
            m.get('type') for m in prop['anyOf']
            if isinstance(m, dict) and m.get('type') not in (None, 'null')
        ]
    return members[0] if len(set(members)) == 1 else None


def coerce_tool_args_to_schema(args: dict, schema: dict) -> dict:
    """Return ``args`` with string-typed scalars coerced to the schema's type.

    Weaker models routinely quote scalars ("nextThoughtNeeded": "false",
    "thoughtNumber": "1") or JSON-encode an object argument as a string.
    External MCP tools were already repaired at dispatch by
    MCPManager._coerce_argument_types, but builtin (dynamic-loader) tools
    receive their arguments verbatim, and the executor's own schema
    validation ran on the raw values, so an enum of integers rejected "5".
    This runs once, for every tool, before validation.

    Only unambiguous repairs are made; a value that cannot be coerced is
    returned unchanged so the real validation error surfaces. Keys the
    schema does not describe pass through untouched.
    """
    if not args or not isinstance(args, dict) or not isinstance(schema, dict):
        return args
    properties = schema.get('properties')
    if not isinstance(properties, dict):
        return args
    out = dict(args)
    for key, value in args.items():
        prop = properties.get(key)
        if not isinstance(prop, dict):
            continue
        expected = _schema_expected_type(prop)
        if expected is None:
            continue
        new = value
        if isinstance(value, str):
            s = value.strip()
            if expected == 'boolean':
                low = s.lower()
                if low in _TRUE_STRINGS:
                    new = True
                elif low in _FALSE_STRINGS:
                    new = False
            elif expected == 'integer':
                try:
                    new = int(s)
                except ValueError:
                    try:
                        f = float(s)
                        if f.is_integer():
                            new = int(f)
                    except ValueError:
                        pass
            elif expected == 'number':
                try:
                    new = int(s) if '.' not in s and 'e' not in s.lower() else float(s)
                except ValueError:
                    pass
            elif expected in ('object', 'array'):
                try:
                    parsed = json.loads(s)
                except (json.JSONDecodeError, TypeError):
                    parsed = None
                if (expected == 'object' and isinstance(parsed, dict)) or \
                        (expected == 'array' and isinstance(parsed, list)):
                    new = parsed
        elif expected == 'string' and isinstance(value, (int, float)) and not isinstance(value, bool):
            new = str(value)
        elif expected == 'integer' and isinstance(value, float) and value.is_integer():
            new = int(value)
        if new is not value:
            logger.debug(f"🔧 ARG_COERCE: {key}={value!r} -> {new!r} per schema type '{expected}'")
            out[key] = new
    return out


def validate_tool_args_against_schema(tool_name: str, args: dict, schema: dict) -> Optional[str]:
    """
    Validate tool arguments against the tool's input schema.
    
    Returns None if valid, or a self-correcting error message string if invalid.
    This enables the model to automatically retry with corrected parameters.
    """
    if not schema:
        return None
    
    properties = schema.get('properties', {})
    required = schema.get('required', [])
    
    errors = []
    
    # Check required parameters
    for param in required:
        if param not in args or args[param] is None or args[param] == '':
            param_info = properties.get(param, {})
            param_desc = param_info.get('description', 'No description')
            errors.append(f"- '{param}' is REQUIRED but missing. Description: {param_desc}")
    
    # Check enum values
    for param, value in args.items():
        if param in properties:
            param_schema = properties[param]
            allowed_values = param_schema.get('enum')
            if allowed_values and value not in allowed_values:
                errors.append(f"- '{param}' value '{value}' is invalid. Allowed values: {allowed_values}")
    
    if not errors:
        return None
    
    # Build self-correcting error message
    error_lines = [
        "TOOL CALL FAILED - PARAMETER VALIDATION ERROR",
        "",
        f"You called: {tool_name}",
        f"You provided: {json.dumps(args)}",
        "",
        "PROBLEMS FOUND:",
    ]
    error_lines.extend(errors)
    error_lines.append("")
    error_lines.append(f"Required parameters: {required if required else 'None'}")
    
    # Add parameter details for guidance
    if properties:
        error_lines.append("")
        error_lines.append("Parameter details:")
        for param, param_schema in properties.items():
            param_type = param_schema.get('type', 'any')
            param_desc = param_schema.get('description', '')
            param_enum = param_schema.get('enum')
            req_marker = " (REQUIRED)" if param in required else ""
            
            line = f"- {param}{req_marker}: {param_type}"
            if param_enum:
                line += f" - allowed: {param_enum}"
            error_lines.append(line)
            if param_desc:
                # Truncate long descriptions
                desc_preview = param_desc[:100] + "..." if len(param_desc) > 100 else param_desc
                error_lines.append(f"    {desc_preview}")
    
    error_lines.append("")
    error_lines.append("Retry with corrected parameters.")
    
    return "\n".join(error_lines)

class StreamingToolExecutor:
    # The diff-apply hold ends for a server-started turn nobody is attached
    # to (chat_turn_relay.has_viewer): with no browser there is nobody to
    # click Apply.  app/utils/server_turn.py asks for the hold only when
    # this is set.
    DIFF_HOLD_NEEDS_VIEWER = True
    # A turn a person sent that loses its credential after it has done work
    # waits for the credential to be renewed and repeats the failed model
    # call (_hold_for_credentials).  Ending it there left the work unfinished
    # and Retry started the turn over (conversation 665627e5, 2026-12-07).
    AUTH_WAIT_MAX_SECONDS = 12 * 3600
    AUTH_WAIT_POLL_SECONDS = 20.0
    # Waits in a row with no completed model call between them; past this
    # the error is shown, so a check that disagrees with the endpoint
    # cannot keep a turn cycling.
    AUTH_WAIT_MAX_CONSECUTIVE = 3
    _AUTH_WAIT_DECISION = 'auth_wait_decision'
    def __init__(self, profile_name: Optional[str] = None, region: str = 'us-west-2', model_id: Optional[str] = None,
                 model_override: Optional[str] = None, endpoint_override: Optional[str] = None):
        """
        Args:
            model_override: Optional model name/alias/portable tier
                (xsmall/small/base/medium/large/frontier) to use for THIS
                executor instance instead of the global ZIYA_MODEL env var.
                Lets a decomposed task (Task Card block, delegate) run on
                a cheaper or more capable model than the top-level
                conversation without touching global state. Ignored when
                model_id is also provided (model_id wins outright).
            endpoint_override: Optional endpoint (bedrock/google/openai/
                anthropic/zai) to use for THIS executor instance instead
                of the global ZIYA_ENDPOINT env var. Combine with
                model_override to route a task to an entirely different
                provider.
        """
        
        # Only initialize Bedrock client for Bedrock endpoints
        # Also create provider for the new normalized streaming interface.
        # During migration, both self.bedrock and self.provider coexist.
        self.provider = None
        from app.agents.models import ModelManager
        endpoint = endpoint_override or ziya_env("ZIYA_ENDPOINT")
        model_name = model_override or ziya_env("ZIYA_MODEL")
        self.model_config = ModelManager.get_model_config(endpoint, model_name)
        self.endpoint = endpoint
        # The session region was resolved for the SERVER-WIDE model.  A model
        # pinned to this conversation may not be served there (2026-10-07:
        # global.anthropic.claude-fable-5-1 sent from eu-west-1, which the
        # eu failover had written, and rejected).  Clamp once, for this
        # request only, before the model id is resolved and the client and
        # provider are built from ``region``; a model with a profile for the
        # session's geography keeps it (see app/utils/model_region.py).
        from app.utils.model_region import region_for_model
        _clamped = region_for_model(region, self.model_config)
        if _clamped != region:
            logger.info(f"🌍 REGION: {region} -> {_clamped} for {model_name or 'default model'}")
        region = region_for_model(region, self.model_config)
        # Kept for the usage ledger: prices are keyed by billing endpoint +
        # resolved model id + region (design/CostModel.md).
        self.region = region
        
        # Use provided model_id or get from ModelManager (which handles region-specific IDs)
        if model_id:
            self.model_id = model_id
            logger.debug(f"StreamingToolExecutor: Using provided model_id: {self.model_id}")
        else:
            config_model_id = self.model_config.get('model_id') if self.model_config else None
            if config_model_id:
                # Use ModelManager's region-aware resolution
                self.model_id, _ = ModelManager._get_region_specific_model_id_with_region_update(
                    config_model_id, region, self.model_config, model_name
                )
                logger.debug(f"StreamingToolExecutor: Resolved model_id from config: {self.model_id} (config was: {config_model_id})")
            else:
                raise ValueError("No model_id configured. Set ZIYA_MODEL or provide model_id parameter.")
        
        # Mantle-routed models (endpoint_override: bedrock-mantle) are not
        # served by bedrock-runtime — a boto3 client here would only be used
        # by the baseline calibration probe, which then fails with
        # "on-demand throughput isn't supported". Treat them as non-Bedrock.
        _mantle = (self.model_config or {}).get("endpoint_override") == "bedrock-mantle"
        if endpoint == "bedrock" and not _mantle:
            # Use ModelManager's wrapped bedrock client for proper extended context handling
            try:
                self.bedrock = ModelManager._get_persistent_bedrock_client(
                    aws_profile=profile_name,
                    region=region,
                    model_id=self.model_id,
                    model_config=self.model_config
                )
                logger.debug(f"🔍 Using ModelManager's wrapped bedrock client with extended context support")
            except (ImportError, AttributeError, ValueError, KeyError) as e:
                logger.warning(f"🔍 Could not get wrapped client, falling back to direct client: {e}")
                # Fallback to direct client creation
                session = boto3.Session(profile_name=profile_name)
                self.bedrock = session.client(
                    'bedrock-runtime',
                    region_name=region,
                    config=BotoConfig(
                        max_pool_connections=50,
                        retries={'max_attempts': 3, 'mode': 'adaptive'},
                    )
                )
        else:
            # Non-Bedrock endpoints don't need a bedrock client
            self.bedrock = None
            logger.debug(f"Skipping Bedrock client initialization for endpoint: {endpoint}")

        # Create the provider (normalized interface for all endpoints)
        try:
            from app.providers.factory import create_provider
            self.provider = create_provider(
                endpoint=endpoint,
                model_id=self.model_id,
                model_config=self.model_config or {},
                aws_profile=profile_name,
                region=region,
            )
            logger.info(f"StreamingToolExecutor: created {self.provider.provider_name} provider")
            from app.utils.execution_path_stats import record
            record(f"pipeline_provider_created:{self.provider.provider_name}")
        except (ImportError, ValueError, TypeError, KeyError, RuntimeError) as e:
            logger.warning(f"StreamingToolExecutor: provider creation failed ({e}); streaming will error out")
            from app.utils.execution_path_stats import record
            record("pipeline_provider_failed")
            self.provider = None

    @staticmethod
    def _normalize_tool_name(tool_name: str) -> str:
        """
        Normalize tool names to handle common malformations.
        Examples:
            'mcp_run_shell_command' -> 'run_shell_command'
            'mcp_$mcp_run_shell_command' -> 'run_shell_command'
            'run_shell_command' -> 'run_shell_command'
        """
        # Remove all 'mcp_' prefixes (handles repeated prefixes like mcp_$mcp_)
        normalized = tool_name
        while normalized.startswith('mcp_') or '_mcp_' in normalized:
            normalized = normalized.replace('mcp_', '', 1)
            # Also clean up any remaining $ or special chars after mcp_ removal
            normalized = normalized.lstrip('$_')
        return normalized

    def _normalize_sequential_thinking_args(self, actual_tool_name: str, args: dict) -> dict:
        """Auto-fill sequentialthinking's bookkeeping numbers when omitted.

        The sequential-thinking MCP tool's schema requires thoughtNumber and
        totalThoughts, but several models (notably GLM) routinely send only
        'thought' + 'nextThoughtNeeded'. Those numbers are pure bookkeeping
        the server echoes back — re-prompting the model to restate the same
        thought just to add them burns a full provider round-trip per
        thinking step (observed looping for dozens of iterations). Synthesize
        sane defaults instead: a monotonic per-turn thoughtNumber (tracked on
        the executor instance) and a totalThoughts that never trails it. A
        model-supplied value always wins via setdefault.

        Scoped to sequentialthinking only — other tools' required params can
        be semantically load-bearing (a shell 'command', a line 'offset'),
        so they must still fail loudly rather than be silently defaulted.
        """
        if actual_tool_name != 'sequentialthinking' or not isinstance(args, dict):
            return args
        # Models occasionally double-escape newlines in the tool-use JSON
        # (emitting \\n on the wire), so json.loads yields literal
        # backslash-n sequences instead of newlines and the thought renders
        # as one run-on line with visible "\n" marks.  Detect the signature
        # of that failure — escape sequences present but not a single real
        # newline in a thought long enough to have wanted line breaks — and
        # decode.  A thought containing genuine newlines is left untouched.
        thought = args.get('thought')
        if isinstance(thought, str) and '\n' not in thought and '\\n' in thought:
            args['thought'] = (
                thought.replace('\\n', '\n').replace('\\t', '\t')
            )
            logger.debug("🧠 SEQ_THINKING_UNESCAPE: decoded double-escaped newlines in thought")
        if 'thoughtNumber' in args and 'totalThoughts' in args:
            return args
        n = getattr(self, '_seq_thought_counter', 0) + 1
        self._seq_thought_counter = n
        args.setdefault('thoughtNumber', n)
        # totalThoughts is the model's running estimate; default it to at
        # least the current number so the "current <= total" intuition holds
        # whether thoughtNumber was provided or synthesized.
        args.setdefault('totalThoughts', max(n, args.get('thoughtNumber', n)))
        # nextThoughtNeeded is also schema-required; if the model called the
        # tool at all it is mid-reasoning, so default True.
        args.setdefault('nextThoughtNeeded', True)
        logger.debug(
            f"🧠 SEQ_THINKING_DEFAULTS: filled bookkeeping params "
            f"(thoughtNumber={args['thoughtNumber']}, "
            f"totalThoughts={args['totalThoughts']})"
        )
        return args

    def _decode_chunk_bytes(self, chunk_bytes):
        """
        Safely decode chunk bytes to string for json.loads().
        Handles both bytes and string types for compatibility across Python/boto3 versions.
        """
        if isinstance(chunk_bytes, bytes):
            try:
                return chunk_bytes.decode('utf-8')
            except UnicodeDecodeError as e:
                logger.error(f"Failed to decode chunk bytes: {e}")
                raise
        elif isinstance(chunk_bytes, str):
            return chunk_bytes
        else:
            raise TypeError(f"Unexpected chunk type: {type(chunk_bytes)}")

    def _convert_tool_schema(self, tool):
        """Convert tool schema to JSON-serializable format"""
        if isinstance(tool, dict):
            # Already a dict, but check input_schema
            result = tool.copy()
            input_schema = result.get('input_schema')
            if isinstance(input_schema, dict):
                # Already a dict, use as-is
                pass
            elif hasattr(input_schema, 'model_json_schema'):
                # Pydantic class - convert to JSON schema
                result['input_schema'] = input_schema.model_json_schema()
            elif input_schema is not None:
                # Some other object - try to convert
                try:
                    result['input_schema'] = input_schema.model_json_schema()
                except (AttributeError, TypeError, ValueError):
                    logger.warning(f"🔍 TOOL_SCHEMA: Could not convert input_schema, using fallback")
                    result['input_schema'] = {"type": "object", "properties": {}}
            return result
        else:
            # Tool object - extract properties
            name = getattr(tool, 'name', 'unknown')
            description = getattr(tool, 'description', 'No description')
            
            # Check metadata FIRST — it holds the real MCP server schema.
            # getattr(tool, 'input_schema') returns a Pydantic model auto-generated
            # from _run()'s signature, which shadows the real schema with a generic
            # tool_input wrapper. The real schema has actual parameter names, enums,
            # descriptions, and usage warnings that the LLM needs to see.
            input_schema = None
            if hasattr(tool, 'metadata') and isinstance(getattr(tool, 'metadata', None), dict):
                input_schema = tool.metadata.get('input_schema')
            if input_schema is None:
                input_schema = getattr(tool, 'input_schema', None)
            if input_schema is None:
                input_schema = getattr(tool, 'inputSchema', None)
            if input_schema is None:
                input_schema = {}
            
            logger.debug(f"🔍 TOOL_SCHEMA: Converting tool '{name}', input_schema type: {type(input_schema)}")
            
            # Handle different input_schema types
            if isinstance(input_schema, dict):
                # Already a dict, use as-is
                logger.debug(f"🔍 TOOL_SCHEMA: Tool '{name}' has dict schema with keys: {list(input_schema.keys())}")
            elif hasattr(input_schema, 'model_json_schema'):
                # Pydantic class - convert to JSON schema
                try:
                    input_schema = input_schema.model_json_schema()
                    logger.debug(f"🔍 TOOL_SCHEMA: Converted Pydantic schema for '{name}'")
                except (AttributeError, TypeError, ValueError):
                    logger.warning(f"🔍 TOOL_SCHEMA: Failed to convert schema for '{name}', using empty schema")
                    input_schema = {"type": "object", "properties": {}}
            elif input_schema:
                # Some other object - try to convert
                try:
                    input_schema = input_schema.model_json_schema()
                    logger.debug(f"🔍 TOOL_SCHEMA: Converted object schema for '{name}'")
                except (AttributeError, TypeError, ValueError):
                    logger.warning(f"🔍 TOOL_SCHEMA: Failed to convert schema for '{name}', using empty schema")
                    input_schema = {"type": "object", "properties": {}}
            else:
                logger.warning(f"🔍 TOOL_SCHEMA: Tool '{name}' has no input_schema, using empty schema")
                input_schema = {"type": "object", "properties": {}}
            
            result = {
                'name': name,
                'description': description,
                'input_schema': input_schema
            }
            # Gated, and default=str, because the f-string form ran on EVERY
            # request whether or not debug was enabled: ~4.5ms per request over
            # a 69-tool payload, and a TypeError on any schema holding a
            # non-serializable value.  That exception escaped through the
            # caller's list comprehension (_load_and_prepare_tools), so one bad
            # tool aborted ALL tool loading instead of losing one log line.
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug(
                    "🔍 TOOL_SCHEMA: Final schema for '%s': %s",
                    name, json.dumps(result, indent=2, default=str),
                )
            return result

    def _commands_similar(self, cmd1: str, cmd2: str) -> bool:
        """Check if two shell commands are functionally similar"""
        # Only consider commands similar if they are nearly identical
        # Remove minor variations like different head counts
        def normalize(cmd):
            return cmd.replace('head -20', 'head').replace('head -30', 'head').replace(' | head', '').strip()
        
        norm1, norm2 = normalize(cmd1), normalize(cmd2)
        
        # Only consider exact matches as similar to avoid blocking legitimate exploration
        return norm1 == norm2

    def _format_tool_result(self, tool_name: str, result_text: str, args: dict) -> str:
        """Format tool result based on tool type."""
        actual_tool_name = self._normalize_tool_name(tool_name)
        
        if actual_tool_name == 'run_shell_command':
            # For shell commands, return result as-is - frontend will add command to header
            return result_text
        elif actual_tool_name == 'get_current_time':
            # For time tool, clean up the result format
            clean_result = result_text
            # Remove "Input: {}" prefix if present
            clean_result = clean_result.replace('Input: {}\n\nResult:\n', '').strip()
            clean_result = clean_result.replace('Input: {}\n\n', '').strip()
            clean_result = clean_result.replace('Result:\n', '').strip()
            # Remove any remaining "Result:" prefix
            if clean_result.startswith('Result:'):
                clean_result = clean_result[7:].strip()
            return clean_result
        else:
            # For other tools, return result as-is
            return result_text
    
    # Extension-to-Prism-language map. Single source of truth — the frontend
    # never needs its own copy.  Used by _infer_syntax_hint() to derive a
    # content-language tag for tool results so the frontend can apply Prism
    # syntax highlighting generically.
    _EXT_TO_LANG = {
        '.py': 'python', '.pyw': 'python',
        '.js': 'javascript', '.mjs': 'javascript', '.cjs': 'javascript',
        '.ts': 'typescript', '.tsx': 'tsx', '.jsx': 'jsx',
        '.json': 'json', '.jsonl': 'json',
        '.md': 'markdown', '.mdx': 'markdown',
        '.yaml': 'yaml', '.yml': 'yaml', '.toml': 'toml',
        '.html': 'html', '.htm': 'html', '.xml': 'xml', '.svg': 'xml',
        '.css': 'css', '.scss': 'scss', '.less': 'less',
        '.sh': 'bash', '.bash': 'bash', '.zsh': 'bash',
        '.rs': 'rust', '.go': 'go', '.java': 'java',
        '.rb': 'ruby', '.php': 'php', '.swift': 'swift',
        '.c': 'c', '.h': 'c', '.cpp': 'cpp', '.hpp': 'cpp', '.cc': 'cpp',
        '.cs': 'csharp', '.sql': 'sql',
        '.r': 'r', '.R': 'r',
        '.tf': 'hcl', '.hcl': 'hcl',
        '.dockerfile': 'docker', '.Dockerfile': 'docker',
        '.makefile': 'makefile', '.mk': 'makefile',
        '.ini': 'ini', '.cfg': 'ini', '.conf': 'ini',
        '.graphql': 'graphql', '.gql': 'graphql',
        '.proto': 'protobuf',
    }

    def _infer_syntax_hint(self, tool_name: str, args: dict) -> str:
        """Infer a Prism language hint from the tool name and arguments."""
        actual = self._normalize_tool_name(tool_name)
        if actual == 'run_shell_command':
            return 'bash'
        if actual == 'show_document':
            return 'markdown'  # the body is markdown whatever the file type
        # For any tool that operates on a file path, derive from extension
        file_path = args.get('path') or args.get('file_path') or args.get('url') or ''
        if file_path:
            _, ext = os.path.splitext(file_path)
            if ext:
                return self._EXT_TO_LANG.get(ext.lower(), 'text')
        return 'text'

    def _get_tool_header(self, tool_name: str, args: dict) -> str:
        """Get appropriate header for tool display."""
        actual_tool_name = self._normalize_tool_name(tool_name)
        
        if actual_tool_name == 'run_shell_command':
            return 'Shell Command'
        elif actual_tool_name == 'get_current_time':
            return 'Current Time'
        elif actual_tool_name == 'file_read':
            path = args.get('path', '')
            return f'file read: {path}' if path else 'file read'
        elif actual_tool_name == 'file_write':
            path = args.get('path', '')
            return f'file write: {path}' if path else 'file write'
        elif actual_tool_name == 'file_list':
            path = args.get('path', '.')
            return f'file list: {path}'
        elif actual_tool_name == 'show_document':
            path = args.get('path', '')
            return f'document: {path}' if path else 'document'
        else:
            return actual_tool_name.replace('_', ' ').title()

    def _build_early_rejection_events(
        self,
        tool_id: str,
        tool_name: str,
        args: Dict[str, Any],
        error_payload: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        """Build the (tool_start, tool_display, tool_result_for_model) trio
        for a tool call we're rejecting *before* dispatch — schema failure,
        empty args, malformed JSON, missing required parameter, etc.

        The inspect log historically only saw ``tool_result_for_model`` for
        these paths, which made the model's attempt invisible: the user saw
        a free-floating error or rejection text with no command line above
        it.  Emitting ``tool_start`` and ``tool_display`` from here makes
        early rejections render the same way as a normal tool call —
        attempt visible, reason for rejection attached to it — at the cost
        of a small amount of duplicated event-shape boilerplate.

        ``error_payload`` is the same dict that would be the bare
        ``tool_result_for_model``: must carry ``content`` (or ``error``)
        and any tool-specific keys the frontend already understands.

        Returned events:
          1. ``tool_start``  — populates ``toolInputsMap`` so the chat
             marker can render ``$ command\\n…`` for shell tools, and so
             the inspect log shows the attempted args.
          2. ``tool_display`` — replaces the running placeholder with the
             rejection text the user sees in the chat.
          3. ``tool_result_for_model`` — the model-facing payload (this
             is the only event the model itself sees).  Identical shape
             to what the early-rejection sites used to yield directly,
             so the model's downstream behavior is unchanged.
        """
        header_args = args if isinstance(args, dict) else {}
        if tool_name == "run_shell_command" and "command" in header_args:
            display_header = f"$ {header_args['command']}"
        else:
            display_header = self._get_tool_header(tool_name, header_args)

        rejection_text = (
            error_payload.get("content")
            or error_payload.get("error")
            or "Tool call rejected."
        )

        return [
            {
                "type": "tool_start",
                "tool_id": tool_id,
                "tool_name": tool_name,
                "display_header": display_header,
                "args": header_args,
            },
            {
                "type": "tool_display",
                "tool_id": tool_id,
                "tool_name": tool_name,
                "args": header_args,
                "content": rejection_text,
                "is_error": True,
            },
            error_payload,
        ]

    def _get_text_after_last_structured_content(self, text: str) -> str:
        """Get text that appears after the last tool result, diff block, or code block."""
        # Find the last occurrence of structured content markers
        last_positions = []
        
        # Check for tool blocks
        tool_pattern = r'```?```'
        for match in re.finditer(tool_pattern, text, re.DOTALL):
            last_positions.append(match.end())
        
        # Check for diff blocks  
        diff_pattern = r'```diff.*?```'
        for match in re.finditer(diff_pattern, text, re.DOTALL):
            last_positions.append(match.end())
            
        # Check for any code blocks
        code_pattern = r'```.*?```'
        for match in re.finditer(code_pattern, text, re.DOTALL):
            last_positions.append(match.end())
        
        if last_positions:
            # Return text after the last structured content block
            last_pos = max(last_positions)
            return text[last_pos:].strip()
        else:
            # No structured content found, return the entire text
            return text.strip()

    # Phrases that announce intent to act ("Let me check X before writing…").
    # Promoted to a class constant so the pure decider below and the live
    # loop reference one source of truth (was a method-scope local).
    # Consecutive-stall cap for non-prefill incomplete-code-block
    # continuation. A round counts as a "stall" only when it makes no
    # progress (no new fence transitions AND below the big-output bar);
    # the caller resets the counter on progress, so genuine multi-round
    # block completion is effectively unbounded — only a wedged-open
    # fence with no output for this many rounds gives up.
    _BLOCK_CONTINUE_STALL_CAP = 5
    # Consecutive-stall cap for non-prefill intent continuation. Like the
    # block-continue cap, this bounds only *unproductive* intent re-prompts:
    # the caller resets the counter whenever tools executed since the last
    # intent-continue (real progress), so intent → work → intent → work is
    # unbounded, while intent → intent → intent with no work between gives
    # up after this many consecutive no-progress rounds.
    _INTENT_CONTINUE_STALL_CAP = 3
    # How long (seconds) the pre-end feedback check polls for in-flight user
    # feedback before ending a turn with no tool calls. The feedback
    # WebSocket → shared asyncio.Queue → monitor-task round trip can be
    # delayed well past a short fixed window under event-loop contention
    # (many concurrent streams) or host memory pressure, silently stranding
    # feedback with no error (see ASR: feedback loss investigation). Not
    # user-configurable — this is an internal safety-net tuning value, not
    # a behavior tradeoff any install should need to vary.
    _FEEDBACK_GRACE_SECONDS = 10.0
    _INTENT_PHRASES = (
        'let me check', 'let me look', 'let me examine',
        'let me search', 'let me verify', 'let me read',
        'let me review', 'let me see', 'let me inspect',
        'let me explore', 'let me first', 'let me dig',
        'let me gather', 'let me pull', 'let me grab',
        'let me confirm', 'let me trace', 'let me find',
        'let me locate', 'let me investigate', 'let me run',
        "i'll check", "i'll look", "i'll examine",
        "i'll search", "i'll verify", "i'll read",
        "i'll review", "i'll inspect",
        "i'll gather", "i'll pull", "i'll grab", "i'll confirm",
        "i'll trace", "i'll find", "i'll locate", "i'll investigate",
        "before writing", "before i write",
        "before creating", "before i create",
        "first, let me", "first let me",
        "i need to read", "i need to check",
    )

    def _refusal_chunk(self, *, category, explanation, iteration, started_at,
                       first_content_at, thinking_seen, text_chars, tool_calls,
                       usage, system_content, conversation, tool_count,
                       retries=0) -> dict:
        """The error chunk for a provider refusal, carrying the record of
        where it landed and what was sent (app/utils/refusal_details.py)."""
        from app.utils.refusal_details import refusal_chunk
        _now = time.time()
        _provider = getattr(self, 'provider', None)
        return refusal_chunk(
            category=category, explanation=explanation, iteration=iteration,
            thinking_seen=thinking_seen, text_chars=text_chars, tool_calls=tool_calls,
            usage=usage, elapsed_s=_now - started_at,
            streamed_s=(_now - first_content_at) if first_content_at else None,
            model=getattr(self, 'model_id', None),
            provider=getattr(_provider, 'provider_name', None),
            request_id=getattr(_provider, 'last_request_id', None),
            system_content=system_content, conversation=conversation,
            tool_count=tool_count, retries=retries,
        )

    def _decide_no_tool_outcome(
        self, *, assistant_text: str, supports_prefill: bool,
        tools_executed: bool, last_stop_reason, iteration: int,
        max_iterations: int, continuation_happened: bool,
        code_block_open: bool, blocked_tools: int,
        prev_is_tool_result: bool, textonly_grace_used: int,
        empty_completion_retry_used: int, block_continue_stalls: int = 0,
        intent_stalls: int = 0, output_tokens: int = 0,
        max_output_tokens: int = 0, oversized_output_used: int = 0,
        repetition_stopped: bool = False,
    ) -> tuple:
        """Pure decision for an iteration where no tool executed.

        Returns ``(verdict, reason, probe)`` with NO side effects — the
        caller performs the yield/append/counter-increment based on the
        verdict.  This is a 1:1 transcription of the inline ladder (see
        .ziya/continuation_decision_map.md); behavior changes are NOT made
        here — they land in a separate diff so each verdict flip is visible.

        verdict ∈ {
          'end'                      — yield stream_end + break
          'continue'                 — plain continue
          'spend_textonly_continue'  — textonly_grace_used += 1; continue
          'inject_max_tokens'        — append assistant + continuation user; continue
          'nudge'                    — textonly_grace_used += 1; append nudge text
                                       block to conversation[-1]; continue
          'spend_empty_retry'        — empty_completion_retry_used += 1; continue
          'correct_oversized_output' — output cap hit with nothing delivered;
                                       oversized_output_used += 1; append a
                                       "split the work" note; continue
          'judge_intent'             — phrase prefilter matched on a clean,
                                       tool-free, non-question turn end; caller
                                       resolves via intent_judge (yes → same
                                       side effects as inject_intent_continue;
                                       no/error → end) and logs the probe with
                                       decider='judge'
          'judge_offer'              — the response ends by offering, or asking
                                       permission, to investigate further; caller
                                       resolves via research_offer (yes → inject
                                       the research-offer note and continue;
                                       no/error → end)
          'block_continue'           — non-prefill: append assistant + "finish the
                                       code block" user turn; caller manages the
                                       progress-reset stall counter; continue
        }
        probe is None or ``(branch, says_continue, decider)`` for _grace_probe.
        """
        # Runaway loop guard
        if blocked_tools >= 3:
            return ('end', 'runaway_loop', None)

        # The provider stream was closed because the model began looping
        # (app/utils/repetition_guard.py). Every continue/nudge/inject branch
        # below would hand the model the same loop to resume, so end the turn;
        # the caller shows REPETITION_NOTICE so the cut is not silent.
        if repetition_stopped:
            return ('end', 'repetition_stopped', None)

        if assistant_text.strip():
            # (a) Non-prefill gate — decided by stop_reason==max_tokens ONLY.
            if not supports_prefill and not tools_executed:
                if last_stop_reason == 'max_tokens' and iteration < max_iterations - 1:
                    return ('inject_max_tokens', 'max_tokens_continue', None)
                # Bug-① sibling: a non-prefill model cut off mid-code-block on
                # a CLEAN stop is unreachable by branch (c)'s code_block_open
                # check below (this gate returns first). An unclosed fence is
                # objective evidence of truncation, so inject a follow-through
                # to finish the block. Bounded by the consecutive-stall cap;
                # the caller resets that counter on progress (new fence
                # transitions or large output), so a genuine multi-round diff
                # is effectively unbounded while a wedged-open fence gives up.
                _clean_stop_blk = last_stop_reason in ('end_turn', 'stop', 'stop_sequence', None)
                if (code_block_open and _clean_stop_blk
                        and block_continue_stalls < self._BLOCK_CONTINUE_STALL_CAP):
                    return ('block_continue', 'no_prefill_block_continue',
                            ('NO_PREFILL_BLOCK', True, 'open_fence'))
                # Inline sibling of the open-fence branch: a CLEAN stop whose
                # text ends INSIDE an unclosed inline-code span (odd single-
                # backtick count after paired fences are removed) is likewise
                # objective truncation — a complete answer virtually never
                # ends mid-span. Observed live on claude-fable-5: the 35-char
                # reply 'The bug is clear: `DirectoryBrowser' cut mid-identifier
                # inside an open backtick and was reported as end_turn. Same
                # bounded continuation mechanism as open_fence.
                if (not code_block_open and _clean_stop_blk
                        and self._has_unclosed_inline_code(assistant_text)
                        and block_continue_stalls < self._BLOCK_CONTINUE_STALL_CAP):
                    return ('block_continue', 'no_prefill_block_continue',
                            ('NO_PREFILL_BLOCK', True, 'open_inline'))
                # Bug ① fix: a non-prefill model that announces intent to act
                # ("Let me run the test first…") and stops on a CLEAN end_turn
                # was previously cut off here — the intent-aware branches (b)/(e)
                # below are unreachable for non-prefill models because this gate
                # returns first. If the text shows intent, the stop is clean
                # (not a cutoff), and the textonly grace budget allows, grant a
                # continuation via the same inject mechanism so the announced
                # work actually runs. Bounded by textonly_grace_used to prevent
                # an intent-narration loop. NOT gated on iteration==0: a model
                # that announces intent, does a long productive tool cycle, then
                # announces more intent must be allowed to continue. The
                # intent_stalls counter (reset by the caller on tool progress)
                # bounds only CONSECUTIVE no-progress intents, so genuine
                # intent→work→intent is unbounded while a pure narration loop
                # still gives up.
                _clean_stop = last_stop_reason in ('end_turn', 'stop', 'stop_sequence', None)
                _has_intent = any(p in assistant_text.lower() for p in self._INTENT_PHRASES)
                # A response that ENDS by asking the user a question is
                # explicitly handing the turn back, not announcing an action
                # it's about to take. The intent phrases ("let me check…",
                # "I'll write…") read identically in both cases, so the
                # trailing question mark is the only content-free signal that
                # separates "I will do X once you answer" (yield — must NOT
                # re-prompt) from "I am about to do X now" (continue). This is
                # purely subtractive: it only suppresses the inject, never adds
                # one, so worst case we decline to auto-continue a genuine
                # "let me check X?" — where letting the user answer is correct.
                _yields_to_user = assistant_text.rstrip().endswith('?')
                # An investigation that stops to ask whether it should keep
                # investigating ("Want me to trace X?", "I can check Y if you'd
                # like") is not a hand-back the user wants. Prefilter only: the
                # caller's judge ends the turn for an offer of an action that
                # changes something, a choice between outcomes, or a request
                # for something only the user has. Shares intent_stalls, with
                # its own tighter cap.
                if (_clean_stop and intent_stalls < RESEARCH_OFFER_STALL_CAP
                        and looks_like_research_offer(assistant_text)):
                    return ('judge_offer', 'no_prefill_offer_prefilter', None)
                if (_clean_stop and _has_intent and not _yields_to_user
                        and intent_stalls < self._INTENT_CONTINUE_STALL_CAP):
                    # Prefilter only — substring matching cannot distinguish a
                    # genuine dangling announcement from an intent phrase inside
                    # quoted/drafted content, a conditional-on-the-user future,
                    # negation, or past tense (all observed false positives).
                    # The caller resolves this provisional verdict with a cheap
                    # judge call and logs the probe itself (decider='judge'),
                    # so no probe is returned here.
                    return ('judge_intent', 'no_prefill_intent_prefilter', None)
                return ('end', 'no_prefill_end',
                        ('NO_PREFILL_INTENT', False, 'phrase_yields' if _yields_to_user else 'phrase'))

            # (b) Short stable response (iter>=1, <50 chars) — intent phrase.
            if iteration >= 1 and len(assistant_text.strip()) < 50:
                has_intent = any(p in assistant_text.lower() for p in self._INTENT_PHRASES)
                probe = ('SHORT_INTENT', has_intent, 'phrase')
                if has_intent and textonly_grace_used < 3:
                    return ('spend_textonly_continue', 'short_intent_grace', probe)
                return ('end', 'short_stable', probe)

            # (c) Incomplete code block still open.
            if code_block_open:
                return ('continue', 'incomplete_block', None)

            # (d) A continuation just happened.
            if continuation_happened:
                return ('continue', 'continuation_complete', None)

            # (e) Substantial commentary after last block — intent phrase.
            text_after_last_block = self._get_text_after_last_structured_content(assistant_text)
            word_count_after_block = len(text_after_last_block.split()) if text_after_last_block else 0
            if (word_count_after_block >= 20 and
                    text_after_last_block.rstrip().endswith(('.', '!', '?'))):
                has_intent = any(p in assistant_text.lower() for p in self._INTENT_PHRASES)
                probe = ('TEXTONLY', has_intent, 'phrase')
                if (not tools_executed and has_intent
                        and textonly_grace_used < 1 and iteration == 0):
                    return ('spend_textonly_continue', 'textonly_grace', probe)
                return ('end', 'complete_response', probe)

            # (f) Heuristic: text shape suggests more is coming.
            text_end = assistant_text[-200:].strip()
            suggests_continuation = (
                text_end.endswith((':')) or
                assistant_text.endswith('```') or
                (word_count_after_block < 20 and
                 not text_after_last_block.rstrip().endswith(('.', '!', '?')))
            )
            if suggests_continuation and iteration < 2:
                return ('continue', 'suggests_continuation', None)
            return ('end', 'stream_end', None)

        # No text below this point.
        # The loop is range(max_iterations), so the last valid index is
        # max_iterations-1; only there is there no budget left to recover in.
        # This was previously a hardcoded 100, which ignored the configured
        # limit entirely: past iteration 100 a single transient empty
        # completion ended the turn outright, discarding the still-unused
        # nudge/retry budget below. Those paths are each independently
        # bounded (grace cap, retry cap, blocked_tools runaway guard), so
        # they -- not this check -- are what prevent a runaway loop.
        if iteration >= max_iterations - 1:
            return ('end', 'max_iterations', None)

        # (g)/(h) No text, no tools.
        # A refusal is a deterministic classifier verdict on the payload, not a
        # transient empty completion: re-issuing the identical body is rejected
        # identically while re-writing the whole cache prefix each attempt. Stop
        # immediately so the caller can surface it instead of burning the retry
        # budget on three guaranteed-identical rejections.
        if last_stop_reason == 'refusal':
            return ('end', 'refusal', None)

        # Output budget exhausted with nothing delivered. The model DID
        # generate (output_tokens at the cap) but produced no text and no
        # complete tool call -- typically one tool_use whose arguments were
        # cut mid-JSON, or reasoning that consumed the whole budget. A bare
        # re-issue is deterministic at the same cap (observed: two identical
        # 4096-token empty completions, then a silent end), and the
        # empty-after-tools nudge tells the model the wrong thing. Correct
        # once; if it recurs without progress, end with a reason the caller
        # surfaces. Gated on output_tokens so a genuinely empty completion
        # that merely reports max_tokens keeps the existing retry ladder.
        _is_cutoff = last_stop_reason in ('max_tokens', 'length')
        _hit_cap = output_tokens > 0 and (
            not max_output_tokens or output_tokens >= 0.9 * max_output_tokens)
        if _is_cutoff and _hit_cap:
            if oversized_output_used < 1:
                return ('correct_oversized_output', 'oversized_output', None)
            return ('end', 'oversized_output', None)

        # stop_reason None is a transport drop, not a model decision:
        # last_stop_reason is reset per iteration and set only from a
        # StreamEnd, and every provider's StreamEnd carries a concrete reason.
        # Re-issue the identical request rather than nudging (the model said
        # nothing to nudge against) or ending. Shares the two-attempt
        # empty-completion budget, so a provider that drops every request
        # falls through to the regular ladder below.
        if last_stop_reason is None and empty_completion_retry_used < 2:
            return ('spend_empty_retry', 'dropped_stream_retry', None)

        # Option A: gate the empty-after-tools nudge on stop_reason. A clean
        # end_turn/stop (or a drop whose retry budget is spent) means the
        # model signaled "done" — nudge at most ONCE then respect it; only a
        # genuine cutoff (max_tokens/length) keeps the up-to-3 recovery
        # budget. Mirrors the live ladder.
        _empty_cap = 3 if _is_cutoff else 1
        if prev_is_tool_result and textonly_grace_used < _empty_cap:
            return ('nudge', 'empty_after_tools_retry',
                    ('EMPTY_AFTER_TOOLS', True, 'stop_reason_gated'))
        if not prev_is_tool_result and empty_completion_retry_used < 2:
            return ('spend_empty_retry', 'empty_completion_retry', None)
        return ('end', 'no_activity', None)

    # An iteration that streams at least this much prose and then calls a
    # tool has very likely produced the answer already; see
    # _should_note_already_shown.
    ALREADY_SHOWN_MIN_CHARS = 1500

    @staticmethod
    def _should_note_already_shown(assistant_text: str, tools_executed: bool) -> bool:
        """True when this iteration's tool_result turn should carry a note
        that the text preceding the tool calls is already on screen.

        Claude treats text before a tool call as a working note and the
        message after the last tool_result as the real answer.  When a
        finished reply is followed by a bookkeeping call (handoff_write,
        memory_propose, bead_*, a file_write of what was just explained),
        the next iteration rewrites the whole answer and the user sees it
        twice (observed: 10.5k chars, handoff_write, then 10.4k chars
        reworded).  Keyed on the amount of prose, not the tool name: the
        shape is the same whatever tool follows the answer."""
        return (bool(tools_executed)
                and len((assistant_text or "").strip())
                >= StreamingToolExecutor.ALREADY_SHOWN_MIN_CHARS)

    @staticmethod
    def _already_shown_note(n_chars: int) -> str:
        return (
            f"[System: The {n_chars:,} characters you wrote before these tool "
            "calls are already displayed to the user as your reply. Do not "
            "repeat, restate or re-summarize them. If the results above change "
            "something, add only that; if they need no comment, end the turn "
            "with at most one short sentence. Continue working only if the "
            "task is genuinely unfinished.]"
        )

    @staticmethod
    def _oversized_output_note(max_output_tokens) -> str:
        """Corrective note for an output-cap hit that delivered nothing."""
        _limit = (f"the output limit of {max_output_tokens} tokens"
                  if max_output_tokens else "the output token limit")
        return (
            f"[System: Your previous response reached {_limit} before any "
            "text or complete tool call was delivered, so nothing from it was "
            "received. This usually means a single tool call's arguments, or "
            "one code block, were too large to fit. Do not resend the same "
            "oversized call. Split the work into several smaller tool calls "
            "or write large content in pieces, then continue.]"
        )

    @staticmethod
    def _append_to_last_user_turn(conversation, text) -> None:
        """Attach text to the trailing user turn rather than adding a second
        consecutive user message, which some models answer with another
        empty completion (see the empty-after-tools nudge)."""
        last = conversation[-1] if conversation else None
        if not last or last.get('role') != 'user':
            conversation.append({'role': 'user', 'content': text})
            return
        content = last.get('content')
        if isinstance(content, list):
            content.append({'type': 'text', 'text': text})
        else:
            last['content'] = f"{content}\n\n{text}" if content else text

    # Patterns indicating the model is narrating tool execution in prose
    # rather than using the tool_use API. Checked OUTSIDE code fences only.
    _FABRICATION_PATTERNS = [
        # Dollar-sign shell prompt followed by a command
        re.compile(r'(?:^|\n)\$\s+\S+', re.MULTILINE),
        # "Output:" or "Result:" followed by multi-line content
        re.compile(r'(?:^|\n)(?:Output|Result|Results|Response):\s*\n', re.MULTILINE),
        # Lines that look like shell command execution narrative
        re.compile(r'(?:^|\n)```\s*\n\$\s+', re.MULTILINE),
        # Exit code indicators not from a real tool
        re.compile(r'\[Exit code: \d+\]'),
    ]

    def _sanitize_assistant_text(self, text: str) -> str:
        """Remove hallucinated tool-call narratives from assistant text.

        Scans text outside of code fences for patterns that indicate the
        model was narrating command execution instead of using the tool API.
        Truncates at the first fabrication boundary to prevent contamination
        of conversation history.

        Returns cleaned text (may be shorter than input).
        """
        if not text or len(text) < 20:
            return text

        # Scan only scannable (non-code) lines for fabrication using the
        # shared CommonMark-faithful scanner from app.hallucination:
        # 3+ tick and ~~~ fences, width-disciplined closers (narrower
        # fences quoted inside a wider fence are inert content), indented
        # code blocks, blockquotes, and inline code spans.
        #
        # The previous inline scanner was a naive 3-4-tick toggle: it
        # missed 5+/6-tick fences entirely and let quoted nested fences
        # flip its state, so legitimately fenced content was scanned as
        # prose and could trigger false truncation of assistant text.
        # ``lines`` is still needed below for the truncation slice.
        lines = text.split('\n')
        first_contaminated_line = None

        for i, line in scannable_line_indices(text):
            # Check this scannable line against fabrication patterns
            for pat in self._FABRICATION_PATTERNS:
                if pat.search(line):
                    first_contaminated_line = i
                    logger.warning(
                        f"\U0001f50d SANITIZE: Detected fabricated tool narrative at line {i}: "
                        f"pattern={pat.pattern}, line={line[:80]}"
                    )
                    break
            if first_contaminated_line is not None:
                break

        if first_contaminated_line is not None:
            # Truncate at the paragraph boundary before contamination
            clean_lines = lines[:first_contaminated_line]
            # Strip trailing whitespace lines
            while clean_lines and not clean_lines[-1].strip():
                clean_lines.pop()
            cleaned = '\n'.join(clean_lines)
            removed_chars = len(text) - len(cleaned)
            logger.warning(
                f"\U0001f50d SANITIZE: Removed {removed_chars} chars of fabricated content "
                f"from assistant text (kept {len(cleaned)}/{len(text)})"
            )
            return cleaned

        return text

    @staticmethod
    def _assistant_text_in_conversation(text: str, conversation: list, lookback: int = 3) -> bool:
        """Check if assistant_text is already in recent conversation history.

        Handles both plain string content and structured content blocks
        (list of dicts from build_assistant_message) so the dedup check
        works regardless of whether tools were involved.  Whitespace at the
        ends is ignored, and text split across several text blocks is read
        as one.
        """
        want = (text or "").strip()
        if not want:
            return False
        for m in conversation[-lookback:]:
            if m.get('role') != 'assistant':
                continue
            content = m.get('content')
            if isinstance(content, str):
                if content.strip() == want:
                    return True
            elif isinstance(content, list):
                texts = [str(b.get('text') or '') for b in content
                         if isinstance(b, dict) and b.get('type') == 'text']
                if any(t.strip() == want for t in texts) or "".join(texts).strip() == want:
                    return True
        return False

    @staticmethod
    def _build_tool_reinforcement_message() -> Dict[str, Any]:
        """Build a corrective user message reminding the model to use tool APIs.

        Injected into the conversation after hallucination detection to break
        the self-reinforcing loop.
        """
        return {
            "role": "user",
            "content": (
                "IMPORTANT: Your previous response contained text that described "
                "running commands or viewing their output, but you did not actually "
                "invoke any tools. You MUST use the tool calling API (tool_use blocks) "
                "to execute commands — do not write prose describing what a command "
                "would return, and do not write raw <invoke> XML tags in your response "
                "text. If you need to run a command, call the tool. If you need to "
                "read a file, call the tool. Never fabricate or imagine tool output, "
                "and never use XML tag syntax as a substitute for the tool_use API."
            ),
        }

    @staticmethod
    def _build_tool_reminder_message() -> Dict[str, Any]:
        """Build a neutral reminder about tool API usage for long conversations.

        Unlike the corrective reinforcement message, this does not accuse the
        model of hallucinating \u2014 it is a gentle nudge to maintain good habits.
        """
        return {
            "role": "user",
            "content": (
                "Reminder: when you need to run commands, read files, or perform "
                "actions, always use the provided tool calling API rather than "
                "describing what the output would be."
            ),
        }

    @staticmethod
    def _build_parrot_corrective_message(parrot_match: Dict[str, Any]) -> Dict[str, Any]:
        """Build a targeted corrective message when the shingle index
        detected the model reproducing a specific prior tool result.

        Unlike the generic fabrication scold, this cites the tool and
        invocation being parroted and offers a concrete recovery path:
        re-call the tool if current state might differ, or quote the
        prior result inside a code fence if referencing it analytically.
        """
        tool_name = parrot_match.get('tool_name') or 'a prior tool'
        tool_use_id = parrot_match.get('tool_use_id') or 'unknown'
        shingle_overlap = parrot_match.get('shingle_overlap', 0)
        line_matches = parrot_match.get('line_matches', 0)
        return {
            "role": "user",
            "content": (
                f"Your response started reproducing the output of `{tool_name}` "
                f"from an earlier invocation (tool_use_id {tool_use_id}, "
                f"{shingle_overlap} shingle overlaps, {line_matches} line matches) "
                "as prose in your assistant text. This is a hallucination pattern: "
                "you are echoing content from a prior real tool result instead of "
                "calling the tool again.\n\n"
                "Choose one of:\n"
                "  1. If the current state might differ from that earlier result, "
                "call the tool again now using the tool_use API.\n"
                "  2. If you were referencing the earlier result analytically, "
                "quote it briefly inside a fenced code block instead of reproducing "
                "it as free prose.\n\n"
                "Do not reproduce tool output as narrative text."
            ),
        }

    async def _execute_fake_tool(self, tool_name, command, assistant_text, tool_results, mcp_manager, tool_id=None):
        """Execute a fake tool call detected in the text stream."""
        actual_tool_name = self._normalize_tool_name(tool_name)
        if actual_tool_name == 'run_shell_command':
            try:
                # The _task_scope envelope is built centrally in
                # MCPManager.call_tool from the task contextvars when the target
                # is the shell server, so every dispatch path (including this
                # text-fence one) carries an active task grant without each
                # path having to construct it. See manager.call_tool.
                result = await mcp_manager.call_tool('run_shell_command', {'command': command.strip()})

                if isinstance(result, dict) and 'content' in result:
                    content = result['content']
                    if isinstance(content, list) and len(content) > 0:
                        result_text = content[0].get('text', str(result))
                    else:
                        result_text = str(result)
                else:
                    result_text = str(result)

                # Caller-supplied tool_id when available so the consumer can
                # synchronize all_tool_calls + tool_results bookkeeping
                # without races; fall back to length-based ID for direct
                # callers (legacy compatibility).
                _id = tool_id or f'fake_{len(tool_results)}'
                display = {
                    'type': 'tool_display',
                    'tool_id': _id,
                    'tool_name': tool_name,
                    'result': result_text
                }
                # Return BOTH the display and the result.  The consumer is
                # responsible for atomically appending to all_tool_calls
                # and tool_results together — this avoids the off-by-one
                # case where tool_results gets a row but all_tool_calls
                # doesn't (which silently corrupts the assistant message
                # and hangs the conversation when filtered for orphans).
                return display, result_text
            except (OSError, RuntimeError, asyncio.TimeoutError, json.JSONDecodeError) as e:
                logger.error(f"Error executing intercepted tool call: {e}")
                return None, None
        return None, None

    def _extract_file_contents_from_messages(self, messages: List[Dict[str, Any]], system_content=None) -> Dict[str, str]:
        """
        Extract file contents from messages for calibration.
        
        Returns:
            Dict mapping file_path -> content
        """
        if system_content:
            first_file = system_content.find('File: ') if isinstance(system_content, str) else -1
            logger.debug(f"📊 EXTRACT: {system_content.count('File: ')} files, {first_file:,} chars overhead")
        
        file_contents = {}
        
        # Check system content first (this is where files are in StreamingToolExecutor)
        content_to_parse = None
        
        if system_content:
            # System content passed directly
            content_to_parse = system_content
        else:
            # Look for system messages in message list
            for message in messages:
                if message.get('role') == 'system':
                    content_to_parse = message.get('content', '')
                    break
        
        if not content_to_parse:
            return {}
            
        if isinstance(content_to_parse, list):
            # Handle multi-part content
            content_to_parse = ' '.join(block.get('text', '') for block in content_to_parse if block.get('type') == 'text')
        
        # Parse file sections from system message
        # Format: "File: path/to/file.py\n[content]\n\n"
        if 'File: ' in content_to_parse:
            logger.debug(f"📊 EXTRACT: Found 'File: ' in content, starting parse...")
            logger.debug(f"📊 EXTRACT: Content preview (first 500 chars): {content_to_parse[:500]}")
            
            # Find where the first file content starts
            first_file_pos = content_to_parse.find('File: ')
            first_file_pos = max(0, first_file_pos)  # Ensure it's always defined
            if first_file_pos > 0:
                logger.debug(f"📊 EXTRACT: First file starts at position {first_file_pos}")
                logger.debug(f"📊 EXTRACT: First file section preview: {content_to_parse[first_file_pos:first_file_pos+200]}")
            
            lines = content_to_parse.split('\n')
            current_file = None
            current_content = []
            files_found = 0
            lines_processed = 0
            lines_skipped_as_line_numbers = 0
            
            for line in lines:
                lines_processed += 1
                
                if line.startswith('File: '):
                    files_found += 1
                    logger.debug(f"📊 EXTRACT: Found file marker #{files_found}: '{line}'")
                    
                    # Save previous file
                    if current_file and current_content:
                        file_contents[current_file] = '\n'.join(current_content)
                        logger.debug(f"📊 EXTRACT: Saved file '{current_file}' with {len(current_content)} lines")
                    elif current_file and not current_content:
                        logger.warning(f"📊 EXTRACT: File '{current_file}' had NO content lines!")
                    
                    # Start new file
                    current_file = line[6:].strip()
                    current_content = []
                    logger.debug(f"📊 EXTRACT: Starting new file '{current_file}'")
                elif current_file:
                        # Skip line number annotations like [001+]
                        # Pattern: [DIGITS<marker>] where DIGITS is 3+ digits, marker is space/+/*
                        # CRITICAL FIX: Don't skip the line, extract content AFTER the marker!
                        actual_line_content = line  # Default: use whole line if no marker
                        
                        if line.startswith('[') and len(line) >= 6:
                            # Find closing bracket
                            bracket_pos = line.find(']', 1)
                            if bracket_pos > 1 and bracket_pos <= 8:  # Support [001 ] to [999999*]
                                inner = line[1:bracket_pos]
                                # Check: at least 3 digits followed by space/+/*
                                if len(inner) >= 4:
                                    digits = inner[:-1]
                                    marker = inner[-1]
                                    if digits.isdigit() and marker in [' ', '+', '*']:
                                        # This IS a line number - extract content after '] '
                                        actual_line_content = line[bracket_pos + 2:] if bracket_pos + 2 < len(line) else ''
                                        lines_skipped_as_line_numbers += 1
                        
                        # DEBUG: Log first few content decisions
                        if lines_processed < first_file_pos + 10:
                            logger.debug(f"📊 LINE_DEBUG: Line {lines_processed}: extracted='{actual_line_content[:80]}'")
                        
                        # Always append the extracted content (even if empty, to preserve line structure)
                        if actual_line_content is not None:
                            current_content.append(actual_line_content)
                
            # Save last file
            if current_file and current_content:
                file_contents[current_file] = '\n'.join(current_content)
                logger.debug(f"📊 EXTRACT: Saved final file '{current_file}' with {len(current_content)} lines")
                
                logger.debug(f"📊 EXTRACT: Processed {lines_processed:,} lines, found {files_found} files, extracted {len(file_contents)} files, skipped {lines_skipped_as_line_numbers:,} line number annotations")
                
                # Log total extracted content
                total_extracted_chars = sum(len(content) for content in file_contents.values())
                logger.debug(f"📊 EXTRACT: Total extracted content: {total_extracted_chars:,} chars from {len(file_contents)} files")
        
        logger.debug(f"📊 CALIBRATION: Extracted {len(file_contents)} files from messages")
        for path in list(file_contents.keys())[:3]:
            logger.debug(f"   {path}: {len(file_contents[path]):,} chars")
        
        return file_contents

    def _cleanup_iteration_resources(self):
        """Clean up iteration-specific resources to prevent memory leaks."""
        # Remove content optimizer - it's per-iteration state
        if hasattr(self, '_content_optimizer'):
            delattr(self, '_content_optimizer')
        if hasattr(self, '_block_opening_buffer'):
            delattr(self, '_block_opening_buffer')

    def _prepare_messages_with_cache_control(self, conversation: List[Dict[str, Any]], iteration: int) -> List[Dict[str, Any]]:
        """
        Prepare messages with cache_control applied to optimize token reuse.
        
        TEMPORARILY DISABLED: Bedrock has a 4-block cache_control limit.
        With system prompt + nested conversation blocks, we exceed this limit.
        
        Strategy:
        - System prompt: Always cached (handled separately)
        - Recent conversation: Cache the last N messages to reuse tool results
        - Keep adding new messages without cache markers
        
        This ensures:
        1. System prompt cached once (codebase files)
        2. Conversation history cached incrementally
        3. Only NEW tool calls/results are fresh tokens
        """
        if iteration == 0 or len(conversation) < 6:
            # First iteration or very short conversation - no conversation caching needed
            return conversation
        
        # CRITICAL: Bedrock allows max 4 cache_control blocks total
        # System prompt uses 1, leaving us 3 for conversation
        # We must consolidate to stay within limits
        
        # CRITICAL: Deep copy to avoid modifying original
        import copy
        messages = copy.deepcopy(conversation)
        total_messages = len(messages)
        
        # STEP 1: Remove ALL existing cache_control markers from conversation
        # This prevents accumulation across iterations
        for msg in messages:
            content = msg.get('content')
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and 'cache_control' in block:
                        del block['cache_control']
        
        logger.debug(f"🔍 CONV_CACHE: Cleaned existing cache markers from {total_messages} messages")
        
        # Keep last 4 messages fresh for rapid tool iteration
        # Last 4 = [assistant with tool_use, user with tool_result, assistant, user]
        cache_boundary = total_messages - 4
        
        if cache_boundary <= 0:
            return messages
        
        # STEP 2: Apply single NEW cache_control at boundary
        # This replaces all old markers with one new marker
        # Total blocks: 1 (system) + 1 (conversation boundary) = 2/4
        msg_at_boundary = messages[cache_boundary]
        content = msg_at_boundary.get('content')
        
        if isinstance(content, str):
            # Simple string - wrap with cache_control
            messages[cache_boundary]['content'] = [
                {
                    "type": "text",
                    "text": content,
                    "cache_control": {"type": "ephemeral"}
                }
            ]
            logger.info(f"🔍 CONV_CACHE: Applied cache at message {cache_boundary} (string content)")
            logger.debug(f"🔍 CONV_CACHE: Applied cache at message {cache_boundary} (string content)")            
        elif isinstance(content, list) and len(content) > 0:
            # Multi-block content - add cache_control to LAST block only
            last_block = content[-1]
            
            if 'cache_control' not in last_block:
                last_block['cache_control'] = {"type": "ephemeral"}
                logger.debug(f"🔍 CONV_CACHE: Applied cache at message {cache_boundary} (multi-block)")
        
        logger.debug(f"🔍 CONV_CACHE: Cache point at message {cache_boundary}/{total_messages}")
        logger.debug(f"   Total blocks: 1 (system) + 1 (conversation boundary) = 2/4 ✓")
        logger.debug(f"   Messages cached: {cache_boundary}, Fresh: {total_messages - cache_boundary}")
        
        return messages

    def _build_provider_config(self, iteration: int, consecutive_empty_tool_calls: int = 0) -> "ProviderConfig":
        """Build a ProviderConfig for the current iteration.

        Translates model_config and environment variables into the
        provider-agnostic ProviderConfig that the provider uses to
        build its request body.
        """
        from app.providers.base import ProviderConfig, ThinkingConfig
        from app.utils.thinking_options import normalize_display

        # How much reasoning to stream back; each provider maps it to its own
        # knob (see app.utils.thinking_options).  Read every iteration so a
        # change in the model-config modal applies to the next request.
        display = normalize_display(ziya_env("ZIYA_THINKING_DISPLAY"))
        thinking = None
        if self.model_config and self.model_config.get('supports_adaptive_thinking'):
            # Adaptive models think by default; only an EXPLICIT off from the
            # settings route (ZIYA_THINKING_MODE=0) omits the thinking block.
            # An unset variable keeps the model default, so a server that has
            # never had its settings saved behaves as before.  Previously the
            # switch was ignored here entirely.
            explicit_off = ("ZIYA_THINKING_MODE" in os.environ
                            and not ziya_env("ZIYA_THINKING_MODE"))
            if not explicit_off:
                effort = ziya_env(
                    "ZIYA_THINKING_EFFORT",
                    default=self.model_config.get('thinking_effort_default', 'high'),
                )
                thinking = ThinkingConfig(enabled=True, mode="adaptive", effort=effort, display=display)
        elif self.model_config and (
            self.model_config.get('supports_thinking_level')
            or str(self.model_config.get('family', '')).startswith('gemini')
        ):
            # Gemini always thinks; pass any per-request effort override
            # (falling back to the model's configured thinking_level) alongside
            # the display tier for include_thoughts.
            effort = ziya_env(
                "ZIYA_THINKING_EFFORT",
                default=self.model_config.get('thinking_level'),
            )
            thinking = ThinkingConfig(enabled=True, mode="enabled", effort=effort or "", display=display)
        elif self.model_config and self.model_config.get('supports_thinking'):
            thinking_on = ziya_env("ZIYA_THINKING_MODE")
            if thinking_on:
                # Non-adaptive thinking models (e.g. z.ai GLM, DeepSeek R1).
                # This branch previously read thinking_on/budget but never
                # built a ThinkingConfig, so config.thinking stayed None and
                # the model never actually thought. Build it, threading the
                # canonical effort level (shared with the adaptive branch and
                # the Claude effort UI) so OpenAI-compatible providers can map
                # it to reasoning_effort.
                effort = ziya_env(
                    "ZIYA_THINKING_EFFORT",
                    default=self.model_config.get('thinking_effort_default', 'high'),
                )
                budget = ziya_env("ZIYA_THINKING_BUDGET")
                thinking = ThinkingConfig(
                    enabled=True, mode="enabled",
                    effort=effort, budget_tokens=budget, display=display,
                )

        # Per-request overrides from active skill modelOverrides
        temp_override = getattr(self, 'temperature_override', None)
        max_tokens_override = getattr(self, 'max_tokens_override', None)

        # Resolve max_output_tokens: skill override > env var > model config > default.
        # The source is kept on the instance so the loop can log it and the
        # oversized-output error can say what set the limit; a process-wide
        # env cap otherwise looks identical to the model's own limit.
        if max_tokens_override:
            effective_max_tokens = max_tokens_override
            self._max_tokens_source = 'skill'
        elif ziya_env("ZIYA_MAX_OUTPUT_TOKENS") is not None:
            effective_max_tokens = ziya_env("ZIYA_MAX_OUTPUT_TOKENS")
            self._max_tokens_source = 'env'
        else:
            effective_max_tokens = (self.model_config.get('max_output_tokens', 16384) if self.model_config else 16384)
            self._max_tokens_source = 'model_config'
        # ZIYA_MAX_OUTPUT_TOKENS is process-global and sized for the
        # top-level conversation's model.  A task block whose scope routes
        # to a different model (model_tier "small" -> Haiku 4.5, cap 64000)
        # still saw that value, and Bedrock refused the request outright
        # ("max_tokens: 70001 > 64000 ... maximum allowed").  The env var
        # and a skill override express a preferred ceiling, not permission
        # to exceed the resolved model's hard limit, so clamp to the cap the
        # model config declares.
        model_cap = (self.model_config or {}).get('max_output_tokens')
        try:
            if model_cap and int(effective_max_tokens) > int(model_cap):
                logger.info(f"max_output_tokens {effective_max_tokens} exceeds "
                            f"{self.model_id if hasattr(self, 'model_id') else 'model'} "
                            f"cap {model_cap}; clamping")
                effective_max_tokens = int(model_cap)
                # Clamped: the binding limit is now the model's own, and
                # advising the user to raise the setting would not help.
                self._max_tokens_source = 'model_config'
        except (TypeError, ValueError):
            pass

        return ProviderConfig(
            max_output_tokens=effective_max_tokens,
            temperature=temp_override,  # None = provider default
            thinking=thinking,
            enable_cache=True,
            use_extended_context=False,
            suppress_tools=(consecutive_empty_tool_calls >= 5),
            model_config=self.model_config or {},
            iteration=iteration,
        )

    @staticmethod
    def _max_tokens_source_hint(source) -> str:
        """The advice sentence for an output-cap error, by limit source."""
        if source == 'env':
            return ('The limit comes from ZIYA_MAX_OUTPUT_TOKENS, which saving Model '
                    'Settings sets for the whole server: raise max output tokens in '
                    'Model Settings (or unset ZIYA_MAX_OUTPUT_TOKENS), or ask for the '
                    'work in smaller pieces.')
        if source == 'skill':
            return ("The limit comes from an active skill's maxOutputTokens override: "
                    'raise it or deactivate the skill, or ask for the work in smaller '
                    'pieces.')
        if source == 'throttle':
            return ('The limit was lowered automatically after throttling, for the '
                    'rest of this turn: retry the turn, or ask for the work in '
                    'smaller pieces.')
        if source == 'model_config':
            return ("That is the model's configured limit, so ask for the work in "
                    'smaller pieces.')
        return 'Ask for the work in smaller pieces.'

    async def _load_and_prepare_tools(self, extra_tools=None, tool_allowlist=None,
                                      messages=None, project_root=None, conversation_id=None,
                                      tool_denylist=None, unattended=False):
        """Load MCP tools, convert schemas, deduplicate, and prepare for provider.

        ``tool_allowlist`` is an optional iterable of tool names (a Task
        block's ``scope.tools``).  When non-empty, the registered tool set is
        narrowed to it plus the always-available floor — see
        app/utils/task_tool_floor.py.  Enforcement lives HERE rather than at
        the call site because this method re-derives the tool list from
        ``create_secure_mcp_tools()``; a caller-side filter (which is what
        task_executor did) was silently discarded, so every task ran with the
        full tool set while its prompt claimed otherwise.

        ``tool_denylist`` is the complement, from the same caller: tools a
        headless task run must never be offered because their consent gate
        would wait for a human who is not there (see
        app/utils/task_tool_floor.py::unattended_denied_tools).

        ``messages`` / ``project_root`` feed session-signal gating
        (app/utils/tool_gating.py): builtin categories that cannot succeed
        in this request (emit_artifact outside a task run, shadow tools with
        no live session, PDF tools with no PDF in play) are dropped from the
        payload so they stop costing tokens every turn.

        Returns:
            tuple: (all_tools, bedrock_tools, builtin_tool_names, internal_tool_names, optional_only_tools)
        """
        from app.mcp.manager import get_mcp_manager
        mcp_manager = get_mcp_manager()
        if not mcp_manager.is_initialized:
            await mcp_manager.initialize()
        from app.mcp.enhanced_tools import DirectMCPTool, create_secure_mcp_tools
        from app.utils.turn_executor import run_on_turn_executor

        # Off the loop: when the cache has expired this builds every tool's
        # wrapper and schema.
        all_tools = await run_on_turn_executor(create_secure_mcp_tools)

        # Per-project tool modes (app/utils/project_tool_modes.py): a project
        # set to gated/autonomous gets an enableable tool (git) even when its
        # category is off globally; disabled removes it.  Before the task
        # allowlist, so a card's allowlist can still narrow the result.
        from app.utils.project_tool_modes import apply_to_tools as _apply_project_modes
        from app.utils.bench_prompt import (
            mcp_filter_for_root, apply_mcp_filter,
            agent_tool_scope_for_root, apply_agent_tool_scope,
        )
        from app.utils.turn_executor import run_on_turn_executor

        # Project modes, the bench filter and the agent scope are read from
        # the project, conversation and agent records on disk.  They are read
        # together on the turn pool, not on the event loop: a file call gives
        # up the GIL, and the loop then waits to get it back from the threads
        # assembling other turns' prompts.  With several turns started at
        # once by chat_spawn that took seconds per turn (watchdog dump,
        # 2026-12-05; tests/test_tool_prep_off_event_loop.py).  The tool list
        # is filtered from the results below, in the order described there.
        def _read_scope(all_tools):
            all_tools, added, removed = _apply_project_modes(
                all_tools, project_root, wrap=DirectMCPTool)
            mcp_filter = mcp_filter_for_root(
                project_root, conversation_id, tools=all_tools, tool_allowlist=tool_allowlist)
            return (all_tools, added, removed, mcp_filter,
                    agent_tool_scope_for_root(project_root, conversation_id))

        all_tools, _pm_added, _pm_removed, _mcp_filter, _agent_turn = \
            await run_on_turn_executor(_read_scope, all_tools)
        if _pm_added or _pm_removed:
            logger.info(
                f"🗂️ PROJECT_TOOL_MODES: added {_pm_added} removed {_pm_removed}"
            )

        # Bench placements (design/capabilities-hub.md): an MCP server shelved
        # at the project or conversation layer stays connected, but its tools
        # are withheld here.  create_secure_mcp_tools() is context-free and
        # cached, so this is the only point with the request's project and
        # conversation in hand.  Before the task allowlist, which may only
        # narrow the set, never restore a shelved server.
        # A within-reach server is withheld too except for what this
        # conversation has LOADED (the chat record's loadedMcp, written by
        # load_server_tools; design/mcp-on-demand.md) or a task scope names.
        # The same step ORDERS the list: builtins, on-hand servers by name,
        # loaded servers in load order, so a load only appends to the array
        # that heads the cached prefix.
        # Native deferral (design/mcp-on-demand.md, "Anthropic's native
        # path"): the API holds within-reach servers' definitions out of
        # context itself, so they are KEPT here and marked defer_loading in
        # the payload below; only shelved servers are dropped.  The tools
        # array is then identical on every request: no prefix miss.
        _native_search = bool(self.provider and self.provider.supports_feature('tool_search'))
        if _native_search:
            from app.utils.bench_prompt import _tool_server as _srv_of
            _before = len(all_tools)
            all_tools = [t for t in all_tools if _srv_of(t) not in _mcp_filter.shelved]
            _n_withheld = _before - len(all_tools)
        else:
            all_tools, _n_withheld = apply_mcp_filter(all_tools, _mcp_filter)
        if _n_withheld:
            logger.info(
                f"🧰 BENCH: withheld {_n_withheld} tool(s) from shelved or "
                f"not-yet-loaded server(s) {sorted(_mcp_filter.withheld | set(_mcp_filter.partial))}"
            )

        # Agent overlay (design/agent-overlay.md): a packaged agent on in
        # this conversation limits MCP servers to the ones its tool list
        # names.  Built-in tools stay.  After the bench filter (a shelved
        # server stays shelved) and before the task allowlist.
        if _agent_turn is not None:
            all_tools, _n_agent = apply_agent_tool_scope(all_tools, _agent_turn)
            if _n_agent:
                logger.info(
                    f"🧰 AGENT: {_agent_turn[0]} limits tools; withheld {_n_agent} from servers it does not name")

        # Headless denial.  After project modes and before the allowlist, so
        # a scope that names a denied tool cannot restore it.  Re-derived HERE
        # from the post-project-modes list when ``unattended`` is set, not
        # only taken from the caller's names: the git builtin is absent from
        # create_secure_mcp_tools() and is ADDED by the project-mode step
        # above (``toolModes: {git: gated}``), so a denylist computed from
        # the bare registry upstream was empty and the first headless run
        # after that change still parked on ``git commit``
        # (cli-3e094857dc39).
        _deny = set(tool_denylist or ())
        if unattended:
            from app.utils.task_tool_floor import unattended_denied_tools
            _deny |= set(unattended_denied_tools(all_tools, project_root))
        if _deny:
            _before = len(all_tools)
            all_tools = [t for t in all_tools if getattr(t, "name", "") not in _deny]
            if len(all_tools) != _before:
                logger.info(f"🔒 TOOL_DENY: headless run withheld {sorted(_deny)}")

        # Apply the task-scope allowlist before anything else derives from
        # all_tools (name sets, schemas, the provider payload) so no
        # downstream structure can leak a filtered-out tool back in.
        if tool_allowlist:
            from app.utils.task_tool_floor import filter_tools_by_scope
            _before = len(all_tools)
            all_tools = filter_tools_by_scope(all_tools, tool_allowlist)
            logger.info(
                f"🔒 TOOL_SCOPE: task allowlist applied — "
                f"{len(all_tools)}/{_before} tools exposed "
                f"(requested: {sorted(tool_allowlist)})"
            )

        # Session-signal gating.  Runs after the scope allowlist so tools
        # the task author named explicitly are protected via ``keep``.  The
        # always-available floor is protected too: a non-empty allowlist
        # only ever comes from the task executor, which unconditionally
        # instructs the model to emit_artifact, so the floor must be in the
        # payload regardless of what the gate signals say.
        from app.utils.tool_gating import detect_session_signals, filter_tools_by_session
        from app.utils.task_tool_floor import effective_tool_names
        # conversation_id keys the gate hysteresis: an opened gate stays open
        # for the conversation so the tool list (head of the cached prefix)
        # never flips back and busts every cache breakpoint.
        # Off the loop: the signals probe the shadow-session registry and the
        # project's PDF index on disk.
        _signals = await run_on_turn_executor(
            detect_session_signals,
            messages=messages, project_root=project_root, conversation_id=conversation_id)
        all_tools, _gated = filter_tools_by_session(
            all_tools, _signals, keep=effective_tool_names(tool_allowlist) or None,
        )
        if _gated:
            logger.info(
                f"🚪 TOOL_GATING: dropped {len(_gated)} tool(s) for this request "
                f"({_signals}): {sorted(_gated)}"
            )
        
        builtin_tool_names = {tool.name for tool in all_tools if isinstance(tool, DirectMCPTool)}
        internal_tool_names = {
            tool.name for tool in all_tools
            if hasattr(tool, 'metadata') and tool.metadata and tool.metadata.get('is_internal')
        }

        # Merge delegate-injected tools
        if extra_tools:
            for tool_instance in extra_tools:
                direct_tool = DirectMCPTool(tool_instance)
                all_tools.append(direct_tool)
                builtin_tool_names.add(direct_tool.name)
                logger.info(f"🔧 Injected extra tool: {direct_tool.name}")
        
        external_count = len(all_tools) - len(builtin_tool_names)
        logger.info(f"🔧 TOOL_LOADING: {len(all_tools)} tools ({external_count} external, {len(builtin_tool_names)} builtin)")
        if external_count > 0:
            external_names = sorted(t.name for t in all_tools if not isinstance(t, DirectMCPTool))
            logger.info(f"🔧 TOOL_LOADING: External tools: {external_names[:10]}{'...' if len(external_names) > 10 else ''}")

        # Build set of tool names where every input param is optional
        optional_only_tools: set = set()
        for _t in all_tools:
            _name = getattr(_t, 'name', '')
            # External MCP tools (SecureMCPTool) carry the server's real JSON
            # schema only in metadata['input_schema']; their args_schema is
            # the pydantic model LangChain infers from _run(tool_input, ...),
            # whose required 'tool_input' would misclassify every external
            # tool as argument-requiring. Consult the dict schema first.
            _meta = getattr(_t, 'metadata', None)
            _dict_schema = _meta.get('input_schema') if isinstance(_meta, dict) else None
            if isinstance(_dict_schema, dict):
                if not _dict_schema.get('required'):
                    optional_only_tools.add(_name)
                    optional_only_tools.add(self._normalize_tool_name(_name))
                continue
            # Builtin tools are wrapped in DirectMCPTool, which carries the
            # pydantic schema on .tool_instance.InputSchema / .args_schema —
            # NOT on the wrapper itself. Probe all three so builtins (beads,
            # etc.) are correctly recognized; otherwise no-arg/optional-only
            # tools get hit with the "EMPTY ARGUMENTS" rejection gate.
            _schema = (
                getattr(_t, 'InputSchema', None)
                or getattr(getattr(_t, 'tool_instance', None), 'InputSchema', None)
                or getattr(_t, 'args_schema', None)
            )
            if _schema is not None:
                _fields = getattr(_schema, 'model_fields', {})
                # A schema with no fields at all (e.g. BeadStatusInput) is
                # inherently zero-arg, so it belongs here too. Only exclude
                # when there is at least one *required* field.
                if all(not f.is_required() for f in _fields.values()):
                    # The gate compares against the mcp_-stripped name, so
                    # register both spellings.
                    optional_only_tools.add(_name)
                    optional_only_tools.add(self._normalize_tool_name(_name))

        # Convert and deduplicate tools
        converted_tools = [self._convert_tool_schema(tool) for tool in all_tools]
        seen_names = set()
        bedrock_tools = []
        for tool in converted_tools:
            tool_name = tool.get('name', 'unknown')
            if tool_name not in seen_names:
                seen_names.add(tool_name)
                if not tool_name.startswith('mcp_') and tool_name not in builtin_tool_names:
                    tool['name'] = f'mcp_{tool_name}'
                bedrock_tools.append(tool)
        if _native_search and _mcp_filter.reach:
            # Search entry first, within-reach servers' tools last with
            # defer_loading; Ziya's loader/search builtins dropped (the API's
            # search replaces them).  Order and content depend only on
            # placement + registered tools, so the array never moves.
            from app.utils.bench_prompt import _tool_server as _srv_of
            from app.utils.mcp_ondemand import native_tool_payload
            _obj_by_name = {c.get('name'): t for t, c in zip(all_tools, converted_tools)}
            bedrock_tools = native_tool_payload(
                [(_obj_by_name.get(c.get('name')), c) for c in bedrock_tools],
                _srv_of, _mcp_filter.reach)
            all_tools = [t for t in all_tools
                         if self._normalize_tool_name(getattr(t, 'name', '')) not in ('load_server_tools', 'search_server_tools')]
            logger.info(f"🔎 TOOL_SEARCH: {len(_mcp_filter.reach)} within-reach server(s) sent deferred")

        return all_tools, bedrock_tools, builtin_tool_names, internal_tool_names, optional_only_tools

    def _build_conversation_from_messages(self, messages):
        """Convert input messages (LangChain or dict format) to provider conversation format.
        
        Returns:
            tuple: (conversation, system_content)
        """
        conversation = []
        system_content = None

        for i, msg in enumerate(messages):
            if hasattr(msg, 'type') and hasattr(msg, 'content'):
                role = msg.type if msg.type != 'human' else 'user'
                content = msg.content
            elif isinstance(msg, str):
                role = 'user'
                content = msg
            else:
                role = msg.get('role', '')
                content = msg.get('content', '')
            
            if isinstance(content, list):
                logger.debug(f"🖼️ Message {i} has multi-modal content with {len(content)} blocks")
            
            if role == 'system':
                # Accumulate rather than overwrite. Multiple 'system' messages
                # legitimately reach this loop: the base system prompt plus one
                # synthetic system message per task-card run injected by
                # _inject_task_results (server.py). A bare overwrite kept only
                # the last, so re-running a card in one conversation surfaced
                # only one instance to the model — and, depending on ordering,
                # could clobber the base prompt entirely. Concatenate so every
                # system contribution reaches the provider's system param.
                if system_content is None:
                    system_content = content
                elif isinstance(system_content, str) and isinstance(content, str):
                    system_content = system_content + "\n\n" + content
                else:
                    # Rare multi-modal/list system content — coerce to text and join.
                    prev_txt = system_content if isinstance(system_content, str) else str(system_content)
                    cur_txt = content if isinstance(content, str) else str(content)
                    system_content = prev_txt + "\n\n" + cur_txt
            elif role in ('user', 'assistant', 'ai'):
                bedrock_role = 'assistant' if role == 'ai' else role
                # Drop turns with empty/whitespace-only content. Persisted
                # empty assistant turns (e.g. from a prior Bedrock empty-200
                # completion) otherwise produce a malformed message array that
                # opus4.8 answers with another empty stream — a self-
                # perpetuating loop. opus4.7 tolerated these; 4.8 does not.
                if self._is_empty_content(content):
                    logger.info(
                        f"🧹 SANITIZE: Dropping empty-content '{bedrock_role}' "
                        f"turn at index {i} before sending to model."
                    )
                    continue
                content = sanitize_message_content(content, f"{bedrock_role} message {i}")
                conversation.append({"role": bedrock_role, "content": content})
        # Merge any consecutive same-role turns left behind (e.g. after an
        # empty assistant turn was dropped, leaving user→user). The Anthropic
        # Messages API requires strictly alternating roles.
        merged = []
        for msg in conversation:
            if merged and merged[-1]["role"] == msg["role"]:
                prev, cur = merged[-1]["content"], msg["content"]
                if isinstance(prev, str) and isinstance(cur, str):
                    merged[-1]["content"] = prev + "\n\n" + cur
                elif isinstance(prev, list) and isinstance(cur, list):
                    merged[-1]["content"] = prev + cur
                else:
                    # Mixed str/list — normalise both to list blocks.
                    pblocks = prev if isinstance(prev, list) else [{"type": "text", "text": prev}]
                    cblocks = cur if isinstance(cur, list) else [{"type": "text", "text": cur}]
                    merged[-1]["content"] = pblocks + cblocks
                logger.info(f"🧹 SANITIZE: Merged consecutive '{msg['role']}' turns.")
            else:
                merged.append(msg)
        return merged, system_content
    @staticmethod
    def _is_empty_content(content) -> bool:
        """True if a message has no usable content (blank string, or a list
        whose text blocks are all empty and which carries no non-text blocks
        such as images/tool_use/tool_result)."""
        if content is None:
            return True
        if isinstance(content, str):
            return not content.strip()
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    if str(block).strip():
                        return False
                    continue
                btype = block.get("type", "text")
                if btype == "text":
                    if (block.get("text") or "").strip():
                        return False
                else:
                    # image, tool_use, tool_result, etc. — meaningful content
                    return False
            return True
        # Unknown type — treat as non-empty to avoid dropping real data.
        return False

    @staticmethod
    def _strip_thinking_blocks(conversation):
        """Remove echoed thinking blocks from every assistant turn.

        Signed ``thinking`` / ``redacted_thinking`` blocks are bound to the
        request that produced them: the system prompt and the message prefix.
        A refusal-recovery retry rewrites one of those (rung 1 the system
        prompt, rung 2 older assistant text), and the API then rejects the
        whole request -- "Invalid signature in thinking block ... The system
        prompt differs from the one this block was created with" -- before
        the smaller payload is evaluated (fable-5-2, 2026-11-10, twice).
        Also called when the tools array changes mid-turn: blocks are bound
        to it too, and on Opus 5.6 the reasoning cannot be carried as text
        instead (measured 2026-12-22: stop_reason refusal, empty content).
        Otherwise a turn keeps every block.

        Tool-search passback blocks stay: they are not bound to the system
        prompt and the tool_use after them needs them.  A turn left empty
        gets a text placeholder (an empty content list is itself a 400).
        Returns the number of blocks removed.
        """
        removed = 0
        for msg in conversation:
            if not isinstance(msg, dict) or msg.get('role') != 'assistant':
                continue
            content = msg.get('content')
            if not isinstance(content, list):
                continue
            kept = [b for b in content
                    if not (isinstance(b, dict)
                            and b.get('type') in ('thinking', 'redacted_thinking'))]
            if len(kept) == len(content):
                continue
            removed += len(content) - len(kept)
            msg['content'] = kept or [{
                "type": "text",
                "text": "[reasoning omitted to retry with a smaller request]"}]
        return removed

    @staticmethod
    def _compact_older_assistant_turns(conversation, keep_last=2, cap=1200):
        """Refusal-recovery rung 2: truncate older large assistant turns.

        Replayed assistant bulk is a measured refusal lever: the same
        conversation that refuses at full size passes with the big
        assistant turn reduced. Keeps the last ``keep_last`` assistant
        turns intact, truncates earlier ones to ``cap`` chars with an
        explicit elision marker. Returns the number of turns compacted.
        """
        marker = "\n\n[...earlier response truncated to reduce request size...]"
        idxs = [i for i, m in enumerate(conversation)
                if m.get('role') == 'assistant']
        compacted = 0
        for i in (idxs[:-keep_last] if keep_last else idxs):
            content = conversation[i].get('content')
            if isinstance(content, str):
                if len(content) > cap + len(marker):
                    conversation[i]['content'] = content[:cap] + marker
                    compacted += 1
            elif isinstance(content, list):
                for bi, block in enumerate(content):
                    if isinstance(block, dict) and block.get('type') == 'text':
                        t = block.get('text') or ''
                        if len(t) > cap + len(marker):
                            content[bi] = {**block, 'text': t[:cap] + marker}
                            compacted += 1
        return compacted

    @staticmethod
    def _count_conversation_chars(conversation: List[Dict[str, Any]]) -> int:
        """Best-effort character count of a conversation, for debug logging.

        Tolerant of malformed entries: a message whose ``content`` key is
        present but ``None`` (an empty / coalesced turn, or a malformed
        record) coerces to an empty block list instead of raising
        ``'NoneType' object is not iterable``. ``dict.get('content', [])``
        only returns the default when the key is ABSENT — a present-but-None
        value returns None, which the prior inline generator then tried to
        iterate. Non-dict messages and non-dict content blocks are skipped.
        """
        total = 0
        for msg in conversation:
            if not isinstance(msg, dict):
                continue
            content = msg.get('content')
            if isinstance(content, str):
                total += len(content)
                continue
            for b in (content or []):
                if not isinstance(b, dict):
                    continue
                btype = b.get('type')
                if btype == 'text':
                    total += len(b.get('text', ''))
                elif btype == 'tool_result' and isinstance(b.get('content'), str):
                    total += len(b.get('content', ''))
                elif btype == 'tool_use':
                    total += len(json.dumps(b.get('input', {})))
                elif btype == 'thinking':
                    # Echoed reasoning is part of the request payload; omitting
                    # it here understates the conversation size that the
                    # size-based guards act on.
                    total += len(b.get('thinking', ''))
        return total

    def _classify_and_handle_error(self, error, error_str, iteration, tool_results,
                                    throttle_state, inter_tool_delay, iteration_usages,
                                    provider_config):
        """Classify an error and determine handling strategy.
        
        Returns:
            dict with keys:
                'type': 'throttling'|'read_timeout'|'transient'|'auth'|'generic'
                'should_retry': bool
                'delay': float (seconds to wait before retry)
                'reduced_max_tokens': int or None
                'error_message': str
                'error_chunk': dict (the chunk to yield to frontend)
        """
        from app.plugins import get_active_auth_provider
        from app.utils.custom_exceptions import KnownCredentialException

        # A missing CA bundle (install removed under a running server, or a
        # bad AWS_CA_BUNDLE) also says "SSL validation failed", which the
        # read-timeout list below treats as a dropped connection: it was
        # retried 5x and shown as a throttling error.  Only a restart (or a
        # path fix) helps, so stop and say that.
        _install_msg = missing_install_message(error_str)
        if _install_msg:
            return {
                'type': 'generic',
                'should_retry': False,
                'delay': 0,
                'reduced_max_tokens': None,
                'error_message': _install_msg,
                'error_chunk': {
                    'type': 'error', 'error_type': 'installation_changed',
                    'content': _install_msg, 'detail': error_str,
                    'can_retry': False,
                },
            }
        
        is_throttling = any(ind in error_str for ind in [
            "ThrottlingException", "Too many tokens", "Too many requests", "Rate exceeded"])
        is_read_timeout = any(ind in error_str for ind in [
            "Read timed out", "ReadTimeoutError", "Read timeout", "request timed out",
            "read operation timed out", "ConnectionResetError", "Connection reset by peer",
            # Connection-quality drops (flaky/unreliable networks): the TLS socket
            # is severed mid-handshake or mid-stream. These are transient and
            # retriable, NOT auth/credential failures.
            "UNEXPECTED_EOF_WHILE_READING", "EOF occurred in violation of protocol",
            "SSL validation failed", "SSLError", "Connection aborted",
            "Connection broken", "EndpointConnectionError", "ConnectionClosedError",
            # urllib3 ProtocolError — socket closed mid-body. This list is
            # independent of the providers' _classify_error, so the phrase must
            # appear in BOTH or a retryable provider event still dies here.
            "ended prematurely", "ProtocolError"])
        # Subset of is_read_timeout: the endpoint was unreachable outright
        # (refused/aborted/closed) rather than merely slow to respond. Both
        # buckets share the same retry/backoff handling below, but the
        # frontend needs a distinct error_type to show "Connection Failed"
        # instead of the misleading "Connection timed out. Retrying..." text.
        is_connection_error = any(ind in error_str for ind in [
            "Connection aborted", "Connection broken", "EndpointConnectionError",
            "ConnectionClosedError", "ConnectionResetError", "Connection reset by peer"])
        # The connection itself failed (as opposed to a slow response).
        # botocore's messages do not carry the class names listed above.
        is_connection_drop = is_connection_error or is_connection_drop_text(error_str)
        is_transient = any(ind in error_str for ind in [
            "internalServerException", "ServiceUnavailableException",
            "The system encountered an unexpected error",
            # Bedrock returned HTTP 200 with a zero-event stream — no
            # exception, no content. bedrock.py's _parse_stream detects the
            # empty stream and yields a retryable ErrorEvent, but the
            # ErrorEvent branch re-raises it as a bare Exception carrying
            # only the message, so this list is the only thing that can
            # classify it. Absent that, it fell through to 'generic':
            # should_retry=False and an error_chunk with no error_type, so
            # task_executor saw an unclassified error, raised
            # TaskExecutorError instead of TaskInfraError, and marked the
            # block "failed" (not "held") while the exception tore down the
            # enclosing deck run past its on_failure policy.
            "Bedrock returned an empty response",
            # Model-side generation glitch: the sampler emitted a malformed
            # toolUse token sequence and Bedrock aborted the stream. Arrives
            # as a botocore EventStreamError raised out of the provider's
            # stream iterator (nova_bedrock._parse_converse_stream), so it
            # reaches here as an unclassified exception rather than an
            # ErrorEvent. Re-issuing usually succeeds on a fresh sample, and
            # the retry is safe because the failed turn's assistant message is
            # never appended to ``conversation`` (that happens only after a
            # clean stream). Note the retry consumes an iteration and runs at
            # the reduced max_output_tokens set below, so it is not byte-
            # identical to the failed request.
            # Previously fell through to 'generic', which killed the whole
            # Task Card deck run on a single recoverable hiccup.
            "modelStreamErrorException",
            "Model produced invalid sequence"])
        # Subset of is_transient with its own, much smaller retry budget.
        # A sampler glitch resolves on the first re-sample; the same
        # malformed-toolUse failure recurring on consecutive attempts means
        # the model cannot produce this tool surface at all (seen with Nova
        # Lite under ~270 tool schemas), and burning the full transport
        # backoff schedule on it only delays the inevitable failure.
        is_model_output_glitch = (
            "Model produced invalid sequence" in error_str
            or "invalid sequence as part of ToolUse" in error_str)

        # The provider already classified this event. Do not throw away its
        # type and hope its message happens to match the legacy word lists.
        provider_type = getattr(error, "error_type", None)
        if provider_type is not None and provider_type != ErrorType.UNKNOWN:
            is_throttling = provider_type == ErrorType.THROTTLE
            is_read_timeout = provider_type == ErrorType.READ_TIMEOUT
            is_connection_error = is_read_timeout
            is_transient = provider_type in (ErrorType.OVERLOADED, ErrorType.SERVER_ERROR)
        elif is_provider_timeout_text(error_str):
            is_read_timeout = True
            is_connection_error = True
        if is_connection_drop and not is_throttling:
            is_read_timeout = True
            is_connection_error = True

        auth_provider = get_active_auth_provider()
        # Network-shaped credential-retrieval failures are excluded before the
        # provider is consulted (app/utils/infra_errors.is_auth_failure); the
        # enterprise provider's own is_auth_error has no such exclusion.
        from app.utils.infra_errors import authorization_denial, is_auth_failure
        # The identity was accepted and the role refused: not an expired
        # credential, and not retried or waited out.  Checked before the
        # provider's type, which files it under AUTH with every other
        # credential-fetch failure.
        _denial = authorization_denial(error_str)
        if _denial:
            return self._authz_error_info(
                _denial, error_str, auth_provider,
                message=str(error) if isinstance(error, KnownCredentialException) else None)
        is_auth = (
            provider_type == ErrorType.AUTH
            if provider_type is not None and provider_type != ErrorType.UNKNOWN
            else is_auth_failure(error, auth_provider)
        )
        
        if is_auth:
            # KnownCredentialException already carries a specific, actionable
            # message (e.g. "Profile 'X' not found, available profiles: ...").
            # Only fall back to the generic auth-provider template for errors
            # detected purely by string-matching (auth_provider.is_auth_error),
            # which have no specific message of their own.
            if isinstance(error, KnownCredentialException):
                error_message = str(error)
            else:
                error_message = auth_provider.get_credential_help_message() if auth_provider else "AWS credentials have expired."
            return self._auth_error_info(error_message, error_str)
        
        if not (is_throttling or is_read_timeout or is_transient):
            return {
                'type': 'generic',
                'should_retry': False,
                'delay': 0,
                'reduced_max_tokens': None,
                'error_message': error_str,
                'error_chunk': {'type': 'error', 'content': f'Error: {error_str}'}
            }
        
        # Update inter-tool delay on throttle
        old_delay = inter_tool_delay['current']
        inter_tool_delay['current'] = min(
            inter_tool_delay['max'],
            inter_tool_delay['current'] * inter_tool_delay['growth_factor'])
        inter_tool_delay['last_was_throttled'] = True
        
        # Track cache health
        if iteration_usages:
            last_usage = iteration_usages[-1]
            total_processed = last_usage.input_tokens + last_usage.cache_read_tokens
            # A cache WRITE with no read is legitimate first-time population
            # (write != read), not a failure.
            if (iteration > 0 and total_processed > 10000
                    and last_usage.cache_read_tokens == 0
                    and last_usage.cache_write_tokens == 0):
                throttle_state['cache_working'] = False
            elif last_usage.cache_read_tokens > 0:
                throttle_state['cache_working'] = True
                throttle_state['last_cache_efficiency'] = last_usage.cache_hit_rate
        
        throttle_state['retry_count'] += 1
        if throttle_state['retry_count'] == 1:
            throttle_state['episode_started'] = time.monotonic()
        if is_model_output_glitch:
            throttle_state['model_output_retries'] += 1
        
        # Calculate backoff delay
        if is_connection_drop:
            time_delay = min(throttle_state['base_delay'] * (2 ** (throttle_state['retry_count'] - 1)), CONNECTION_RETRY_MAX_DELAY)
        elif is_read_timeout:
            time_delay = min(throttle_state['base_delay'] * (2 ** (throttle_state['retry_count'] - 1)), 15)
        else:
            time_delay = min(throttle_state['base_delay'] * (2 ** throttle_state['retry_count']), 30)
        
        # Calculate token reduction
        current_max = provider_config.max_output_tokens
        # The conversation that has priority (app/utils/priority_hold.py)
        # does not end on a rate limit.  Everything else is waiting, so the
        # quota window refills for it alone: it retries soon, for a period,
        # at its full output limit.
        from app.utils import priority_hold as _priority
        priority_retry = is_throttling and _priority.has_priority()
        if priority_retry:
            time_delay = min(time_delay, _priority.THROTTLE_RETRY_DELAY)
        if is_read_timeout or priority_retry:
            reduction = 1.0
        elif throttle_state['cache_working'] == False:
            reduction = 0.5
        elif throttle_state['retry_count'] > 2:
            reduction = 0.6
        else:
            reduction = 0.75
        
        reduced_max = max(int(current_max * reduction), 2048)
        throttle_state['max_output_tokens_override'] = reduced_max
        
        # A dropped connection is retried for a period, not a number of
        # attempts: each attempt fails at once, so five of them span under
        # a minute, which a flaky link does not recover in.
        if is_connection_drop:
            _episode_age = time.monotonic() - throttle_state.get('episode_started', time.monotonic())
            within_budget = _episode_age < CONNECTION_RETRY_SECONDS
        elif priority_retry:
            _episode_age = time.monotonic() - throttle_state.get('episode_started', time.monotonic())
            within_budget = _episode_age < _priority.THROTTLE_RETRY_SECONDS
        else:
            within_budget = throttle_state['retry_count'] <= throttle_state['max_retries']
        should_retry_internally = (
            (is_read_timeout or is_transient or priority_retry) and
            within_budget and
            (not is_model_output_glitch or
             throttle_state['model_output_retries']
             <= throttle_state['max_model_output_retries'])
        )
        
        # Determine error type for frontend
        if is_model_output_glitch:
            error_type = 'transient_service_error'
            if should_retry_internally:
                retry_msg = (f"Model emitted a malformed tool call; re-sampling "
                             f"(attempt {throttle_state['model_output_retries']}"
                             f"/{throttle_state['max_model_output_retries']})...")
            else:
                retry_msg = ("Model repeatedly emitted malformed tool calls. This "
                             "model likely cannot handle the current tool set; "
                             "switch to a more capable model or reduce the "
                             "number of enabled tools.")
        elif is_transient:
            error_type = 'transient_service_error'
            retry_msg = f"AWS service temporarily unavailable after {len(tool_results)} tool execution(s). Retrying..."
        elif is_connection_drop:
            error_type = 'connection_error'
            if should_retry_internally:
                retry_msg = f"Could not reach the model endpoint. Retrying in {time_delay}s... (attempt {throttle_state['retry_count']})"
            else:
                retry_msg = (f"Could not reach the model endpoint after {throttle_state['retry_count']} attempts "
                             f"over {CONNECTION_RETRY_SECONDS // 60} minutes.")
        elif is_connection_error:
            error_type = 'connection_error'
            retry_msg = f"Could not reach the model endpoint. Retrying in {time_delay}s... (attempt {throttle_state['retry_count']}/{throttle_state['max_retries']})"
        elif is_read_timeout:
            error_type = 'throttling_error'
            retry_msg = f"Connection timed out. Retrying in {time_delay}s... (attempt {throttle_state['retry_count']}/{throttle_state['max_retries']})"
        else:
            error_type = 'throttling_error'
            retry_msg = f"AWS rate limit exceeded after {len(tool_results)} tool execution(s). Please wait before retrying."
        
        return {
            'type': 'read_timeout' if is_read_timeout else ('transient' if is_transient else 'throttling'),
            'should_retry': should_retry_internally,
            'delay': time_delay,
            'reduced_max_tokens': reduced_max,
            'error_message': retry_msg,
            'error_chunk': {
                'type': error_type, 'error': error_type,
                'detail': error_str,
                'suggested_wait': 60,
                'is_token_throttling': "Too many tokens" in error_str,
                'iteration': iteration,
                'tools_executed': len(tool_results),
                'can_retry': True,
                'retry_message': retry_msg,
                'is_transient': is_transient,
            }
        }

    def _auth_error_info(self, error_message: str, error_str: str) -> dict:
        """The classification record for a credential failure: never
        retried; the chunk the frontend shows as an authentication error."""
        return {
            'type': 'auth',
            'should_retry': False,
            'delay': 0,
            'reduced_max_tokens': None,
            'error_message': error_message,
            'error_chunk': {
                'type': 'error', 'error': 'authentication_error',
                'error_type': 'authentication_error',
                'content': error_message, 'detail': error_str,
                'can_retry': True, 'retry_message': error_message
            }
        }

    def _authz_error_info(self, denial: dict, error_str: str, auth_provider=None,
                          message: Optional[str] = None) -> dict:
        """The classification record for a refused role.  Its type is not
        'auth', so the turn does not wait for a credential that is not
        the problem (_hold_for_credentials)."""
        from app.utils.infra_errors import authorization_error_chunk
        chunk = authorization_error_chunk(denial, error_str, auth_provider, message)
        return {
            'type': 'authz',
            'should_retry': False,
            'delay': 0,
            'reduced_max_tokens': None,
            'error_message': chunk['content'],
            'error_chunk': chunk,
        }

    async def _credential_failure_behind_timeout(self, iteration: int) -> Optional[str]:
        """When a stream times out, ask whether this endpoint's credential is
        still valid before retrying the timeout.

        A session credential that had expired surfaced as a read timeout
        from the provider host, so the retry ladder spent five attempts and
        printed five urllib3 tracebacks, and the log never named the cause
        (reported 2026-11-30).  Which endpoints have a check, and what it
        is, lives in app/utils/credential_preflight.py; this only asks.
        Returns the help text when the credential is bad; None when it is
        valid, when the check hit the network, or when there is no check.
        Never raises.
        """
        try:
            from app.utils.credential_preflight import credential_failure_async
            help_text = await credential_failure_async(getattr(self, 'endpoint', None))
        except Exception as probe_err:  # noqa: BLE001 -- a failed probe keeps the timeout verdict
            logger.debug(f"credential probe after read timeout failed: {probe_err}")
            return None
        if help_text:
            first = help_text.strip().splitlines()[0] if help_text.strip() else help_text
            logger.error(
                f"🔐 AUTH_ERROR: the read timeout at iteration {iteration} is a credential "
                f"failure; the credential check says: {first}")
        return help_text

    def _auth_wait_applies(self, conversation_id: Optional[str], iteration: int, *,
                           unattended: bool, is_delegate: bool,
                           throttle_state: Dict[str, Any]) -> bool:
        """Whether a credential failure in this turn is waited out.

        Only a turn a person sent that has already done work.  A first model
        call that fails shows the error at once: nothing is lost and the
        person is there.  Task Card runs and delegates hold or fail their
        own way, and a server-started turn is restarted by the spawn
        supervisor.
        """
        if iteration <= 0 or not conversation_id or unattended or is_delegate:
            return False
        if getattr(self, '_background_turn', False):
            return False
        if throttle_state.get('auth_waits', 0) >= self.AUTH_WAIT_MAX_CONSECUTIVE:
            return False
        try:
            from app.utils import chat_spawn
            return not chat_spawn.is_server_turn(conversation_id)
        except Exception as e:  # noqa: BLE001 -- unknown: treat as a person's turn
            logger.debug(f"auth wait: server-turn lookup failed: {e}")
            return True

    async def _hold_for_credentials(self, iteration: int, throttle_state: Dict[str, Any],
                                    cancel_requested) -> AsyncGenerator[Dict[str, Any], None]:
        """Keep the turn open until this endpoint's credential is valid again.

        Yields the chunks to forward (one line of text when the wait starts
        and one when it ends, a heartbeat per check), then
        ``{'type': _AUTH_WAIT_DECISION, 'resume': bool}``.  ``resume`` is
        True when the caller should repeat the failed model call.

        The wait starts only when the credential check
        (credential_preflight.credential_failure) confirms the credential is
        bad.  An endpoint with no check, a skipped check, or a check that
        could not reach the network answers ``resume: False`` at once and
        the caller shows the error as before.  The wait ends without
        resuming when ``cancel_requested()`` is true (Stop, or a message the
        user sent) or after AUTH_WAIT_MAX_SECONDS.  Never raises.
        """
        endpoint = getattr(self, 'endpoint', None)

        async def _still_bad() -> Optional[str]:
            try:
                from app.utils.credential_preflight import credential_failure_async
                return await credential_failure_async(endpoint)
            except Exception as e:  # noqa: BLE001 -- "cannot verify" is not "invalid"
                logger.debug(f"auth wait: credential check failed: {e}")
                return None

        help_text = await _still_bad()
        if not help_text:
            yield {'type': self._AUTH_WAIT_DECISION, 'resume': False}
            return
        throttle_state['auth_waits'] = throttle_state.get('auth_waits', 0) + 1
        said = ' '.join([ln.strip() for ln in help_text.splitlines() if ln.strip()][:2])
        logger.warning(
            f"🔐 AUTH_WAIT: credential failure at iteration {iteration}; the turn waits "
            f"for it to be renewed (up to {self.AUTH_WAIT_MAX_SECONDS:.0f}s)")
        yield {'type': 'text', 'content': (
            f"\n\n🔐 *{said} This turn is waiting and continues by itself once the "
            f"credentials are valid again. Stop ends it.*\n\n")}
        deadline = time.monotonic() + self.AUTH_WAIT_MAX_SECONDS
        resumed = False
        while time.monotonic() < deadline and not cancel_requested():
            await asyncio.sleep(self.AUTH_WAIT_POLL_SECONDS)
            yield {'type': 'heartbeat', 'heartbeat': True}
            if cancel_requested():
                break
            if not await _still_bad():
                resumed = True
                break
        if resumed:
            logger.info(f"🔐 AUTH_WAIT: credential valid again; repeating iteration {iteration}")
            yield {'type': 'text', 'content': "\n\n🔐 *Credentials are valid again; continuing.*\n\n"}
        else:
            logger.info(f"🔐 AUTH_WAIT: ended without a valid credential at iteration {iteration}")
        yield {'type': self._AUTH_WAIT_DECISION, 'resume': resumed}

    def _handle_usage_event(
        self,
        stream_event,
        iteration_usage: 'IterationUsage',
        iteration: int,
        conversation_id: Optional[str],
        conversation: List[Dict[str, Any]],
        system_content,
        throttle_state: dict,
    ) -> None:
        """Process a UsageEvent: update iteration_usage, throttle state, and run calibration.

        This is a pure side-effect method — it mutates *iteration_usage* and
        *throttle_state* in place and returns nothing.  All calibration and
        accuracy-tracking logic that previously lived inline in the streaming
        loop is consolidated here.
        """
        # --- Update iteration usage from provider event ---
        iteration_usage.input_tokens = stream_event.input_tokens or iteration_usage.input_tokens
        iteration_usage.output_tokens = stream_event.output_tokens or iteration_usage.output_tokens
        iteration_usage.cache_read_tokens = stream_event.cache_read_tokens or iteration_usage.cache_read_tokens
        iteration_usage.cache_write_tokens = stream_event.cache_write_tokens or iteration_usage.cache_write_tokens

        total_input = iteration_usage.input_tokens + iteration_usage.cache_read_tokens
        fresh = iteration_usage.input_tokens
        cached = iteration_usage.cache_read_tokens

        # Model's effective input ceiling — needed both by the throttle-risk
        # warning below and by the per-iteration token-budget warning and
        # context-debug snapshot at the end of this method.
        base_limit = self.model_config.get('token_limit', 200000) if self.model_config else 200000
        effective_limit = (
            self.model_config.get('extended_context_limit', base_limit)
            if self.model_config and self.model_config.get('supports_extended_context')
            else base_limit
        )
        # Bedrock reports cache-written tokens separately from input_tokens,
        # so total_input undercounts a cache-creating call by exactly the
        # written amount (mirrors the correction _record_calibration makes).
        _cache_written = iteration_usage.cache_write_tokens
        effective_input = (total_input + _cache_written) if _cache_written > 0 else total_input

        # --- Logging ---
        if iteration == 0:
            logger.debug("Usage from provider:")
            logger.debug(f"   input_tokens: {stream_event.input_tokens}")
            logger.debug(f"   output_tokens: {stream_event.output_tokens}")
            logger.debug(f"   cache_read_tokens: {stream_event.cache_read_tokens}")
            logger.debug(f"   cache_write_tokens: {stream_event.cache_write_tokens}")
        elif cached > 0:
            throttle_state['cache_working'] = True
            throttle_state['last_cache_efficiency'] = iteration_usage.cache_hit_rate
            logger.debug(f"✅ CACHE WORKING: {cached:,} tokens reused")

            # Warn when total tokens approach the model's context limit
            throttle_warn_threshold = int(effective_limit * 0.8)
            if total_input > throttle_warn_threshold:
                logger.warning(
                    f"⚠️  HIGH THROTTLE RISK: Processing {total_input:,} total tokens "
                    f"(limit: {effective_limit:,}, threshold: {throttle_warn_threshold:,})"
                )
                logger.warning(f"   Even though {cached:,} are cached (free),")
                logger.warning("   they STILL count toward 'Too many tokens' rate limits")
                logger.warning("   Consider reducing max_output_tokens on retries")

        # --- Context-size logging (every iteration) ---
        # Log-only.  Until 2026-10-10 this staged a "Context Size Notice" for
        # the model at 85/90/95% ("consider wrapping up", "stop reading new
        # content and summarize now"), which made the model narrate context
        # pressure and refuse ordinary reads in exactly the stretch where
        # users want it working.  The user's surface is the token bar.
        if effective_limit:
            _pct = effective_input / effective_limit
            _fired = throttle_state.setdefault('token_pct_fired', set())
            _crossed = [p for p in (0.85, 0.90, 0.95) if _pct >= p and p not in _fired]
            if _crossed:
                _fired.update(_crossed)
                logger.warning(
                    f"🔔 CONTEXT_SIZE: {int(_pct * 100)}% of input limit "
                    f"({effective_input:,}/{effective_limit:,}); not shown to the model"
                )

        # --- Handoff pressure (every iteration) ---
        # server.py records a chars/4 estimate of the assembled prompt before
        # the send; this is what the provider actually billed, and it moves
        # mid-turn as tool results land, so it overrides that estimate.  The
        # frontend token bar and the drawer read this cache; the bar's own
        # estimate is of the next prompt and cannot include what this turn's
        # tool results added (design/conversation-handoff.md).  Same ceiling as
        # server.py: the user's Max Input Tokens setting first, model limit as fallback.
        # Not for a background turn: the figure belongs to the conversation's own turn.
        if (conversation_id and effective_limit
                and not getattr(self, '_background_turn', False)):
            try:
                from app.agents.models import ModelManager
                from app.utils.handoff_prelude import record_context_pressure
                from app.utils.token_calibrator import payload_text_chars
                _ceiling = (ModelManager.get_model_settings().get("max_input_tokens")
                            or effective_limit)
                # The text size of what was billed lets the tributary-fold
                # gate convert fold savings at this payload's own ratio
                # (tool_history_rewrite.fold_pressure_for).
                record_context_pressure(conversation_id, effective_input, int(_ceiling),
                                        chars=payload_text_chars(system_content, conversation))
            except Exception as e:
                logger.debug(f"Context-pressure record skipped: {e}")

        # --- Context-debug snapshot (every iteration) ---
        # The token numbers are already in hand from the provider event, so
        # the in-memory record is effectively free and always on.  Payload
        # char counts scan the entire submitted conversation (megabytes at
        # the sizes being debugged), so they run only when detailed capture
        # is enabled — the same flag that turns on per-iteration disk
        # persistence inside record_iteration.
        try:
            from app.utils.context_debug import is_enabled as _ctx_detail, record_iteration
            _system_chars = None
            _conv_chars = None
            if _ctx_detail():
                if isinstance(system_content, str):
                    _system_chars = len(system_content)
                elif isinstance(system_content, list):
                    _system_chars = sum(len(b.get('text', '')) for b in system_content if isinstance(b, dict))
                else:
                    _system_chars = 0
                _conv_chars = sum(
                    len(str(m.get('content') if m.get('content') is not None else m.get('parts', '')))
                    for m in conversation
                )
            record_iteration(
                conversation_id, iteration,
                fresh_tokens=fresh, cache_read_tokens=cached,
                cache_write_tokens=_cache_written,
                total_input_tokens=effective_input, effective_limit=effective_limit,
                system_chars=_system_chars, conversation_chars=_conv_chars,
                message_count=len(conversation),
            )
        except Exception as e:  # noqa: BLE001 - diagnostics must never break a turn
            logger.debug(f"context_debug snapshot failed (non-fatal): {e}")

        # A provider may report usage in more than one event per call
        # (Anthropic: input at message_start, output at message_delta).  The
        # iteration-0 bookkeeping below runs on the first event that carries
        # input; run on every event it recorded each calibration sample, and
        # logged the accuracy line, twice.
        _first_input_report = (iteration == 0 and effective_input > 0
                               and not throttle_state.get('iter0_usage_recorded'))
        if _first_input_report:
            throttle_state['iter0_usage_recorded'] = True
        # The tool set this stream's baseline is keyed on (set at stream start).
        _baseline_tools = throttle_state.get('baseline_tools')

        # --- Accuracy tracking (iteration 0 only) ---
        if _first_input_report and conversation_id:
            self._track_estimation_accuracy(
                iteration_usage, conversation, system_content,
                fresh, cached, total_input,
                baseline_tools=_baseline_tools,
            )

        # --- Calibration recording (iteration 0 only) ---
        logger.debug(
            f"📊 Calibration: iter={iteration}, total_input={total_input:,}, "
            f"cache_write={iteration_usage.cache_write_tokens:,}"
        )

        if _first_input_report:
            self._record_calibration(
                iteration_usage, conversation_id, conversation,
                system_content, fresh, cached, total_input,
                baseline_tools=_baseline_tools,
            )

    # -- Private helpers for _handle_usage_event --

    def _track_estimation_accuracy(
        self,
        iteration_usage: 'IterationUsage',
        conversation: list,
        system_content,
        fresh: int,
        cached: int,
        total_input: int,
        baseline_tools=None,
    ) -> None:
        """Compare our token estimate against actual usage from the provider."""
        try:
            try:
                from app.utils.token_calibrator import get_token_calibrator
                calibrator = get_token_calibrator()
                has_calibration = True
            except (ImportError, FileNotFoundError, PermissionError) as e:
                logger.warning(f"📊 CALIBRATION_UNAVAILABLE: {type(e).__name__}: {e}")
                calibrator = None
                has_calibration = False
            except (OSError, RuntimeError, ValueError) as e:
                logger.error(f"📊 CALIBRATION_ERROR: Unexpected error loading calibrator: {e}")
                calibrator = None
                has_calibration = False

            estimated_tokens = 0
            estimation_method = "naive (4.0 chars/token)"  # overwritten below once family is known
            estimation_model_family = None

            if has_calibration:
                try:
                    from app.agents.models import ModelManager
                    model_id = ModelManager.get_model_id()
                    if isinstance(model_id, dict):
                        model_id = list(model_id.values())[0]
                    endpoint = getattr(self, 'endpoint', None) or ziya_env("ZIYA_ENDPOINT")
                    model_name = ziya_env("ZIYA_MODEL")
                    model_config = ModelManager.get_model_config(endpoint, model_name)
                    estimation_model_family = model_config.get('family', 'claude')
                except (ImportError, KeyError, AttributeError) as e:
                    logger.warning(f"📊 ESTIMATE-FAMILY: Failed to get model family: {e}")
                    estimation_model_family = 'claude'

            # Reflect the ratio source actually used by the estimate below.
            # The per-message/content estimators call calibrator.estimate_tokens
            # when has_calibration is set, which uses the learned ratio for this
            # model family when one exists. Label accordingly so the diagnostic
            # stops always claiming "naive" even on calibrated runs.
            if has_calibration and calibrator and estimation_model_family in getattr(calibrator, 'global_by_model', {}):
                _learned = calibrator.global_by_model[estimation_model_family]
                estimation_method = f"calibrated ({_learned:.2f} chars/token, {estimation_model_family})"
            elif has_calibration:
                estimation_method = "calibrated (release defaults)"

            # Estimate tokens from conversation messages — bucketed so the
            # estimate-vs-actual comparison below can attribute any gap to a
            # specific component (chat history vs system_content vs baseline)
            # rather than reporting one lumped number that hides the culprit.
            conversation_tokens = 0
            for msg in conversation:
                conversation_tokens += self._estimate_message_tokens(
                    msg, calibrator, has_calibration, estimation_model_family
                )

            # Baseline overhead: the tool schemas plus the system text the
            # probe measured (everything up to the codebase section), for
            # this stream's own tool set.
            from app.utils.token_calibrator import (
                baseline_tokens_for, has_unpriced_blocks, uncovered_system)
            baseline_overhead = 0
            if has_calibration and estimation_model_family:
                baseline_overhead = baseline_tokens_for(
                    calibrator, estimation_model_family, baseline_tools)

            # System content the baseline does not already cover.  Pricing
            # the whole prompt here counted the template twice.
            system_tokens = 0
            _uncovered_system = uncovered_system(system_content, baseline_overhead)
            if _uncovered_system:
                system_tokens = self._estimate_content_tokens(
                    _uncovered_system, calibrator, has_calibration, estimation_model_family
                )

            estimated_tokens = conversation_tokens + system_tokens + baseline_overhead

            # Compare to actual: everything billed as input, however it was
            # cached.  A call that both read and wrote the cache used to be
            # compared against fresh + written only, dropping what it read.
            cache_written = iteration_usage.cache_write_tokens
            actual_tokens = total_input + cache_written
            error_pct = (abs(estimated_tokens - actual_tokens) / actual_tokens * 100) if actual_tokens > 0 else 0

            # Raw character volume the estimator was handed, so a future
            # capture can tell apart "estimator saw fewer chars" (content
            # assembly gap) from "estimator mis-rated chars->tokens"
            # (calibration). system_content may be a str or list-of-blocks.
            if isinstance(system_content, str):
                system_chars = len(system_content)
            elif isinstance(system_content, list):
                system_chars = sum(len(b.get('text', '')) for b in system_content if isinstance(b, dict))
            else:
                system_chars = 0
            conv_chars = sum(len(str(m.get('content', ''))) for m in conversation)

            # INFO so the gap is collectable without enabling debug. Signed
            # delta (est - actual): negative = we under-counted (the symptom).
            logger.info(
                f"📊 ESTIMATE_ACCURACY: est={estimated_tokens:,} actual={actual_tokens:,} "
                f"delta={estimated_tokens - actual_tokens:+,} (±{error_pct:.1f}%) | "
                f"buckets: conv={conversation_tokens:,} system={system_tokens:,} "
                f"baseline={baseline_overhead:,} | "
                f"chars: conv={conv_chars:,} system={system_chars:,} | "
                f"actual_parts: fresh={fresh:,} cached={cached:,} cache_write={cache_written:,} "
                f"({estimation_method})"
            )

            # Keep the baseline in check with what was billed.  The calibrator
            # only moves it when the baseline dominates the request, so the
            # error of the content estimate cannot leak into it; images and
            # documents are not priced above, so such a request is skipped.
            if (has_calibration and calibrator and baseline_tools is not None
                    and baseline_overhead > 0 and not has_unpriced_blocks(conversation)):
                calibrator.observe_baseline(
                    estimation_model_family, baseline_tools,
                    actual_tokens, conversation_tokens + system_tokens)
        except (ImportError, KeyError, AttributeError, ValueError, ZeroDivisionError) as e:
            logger.debug(f"Error in accuracy tracking: {e}")

    @staticmethod
    def _estimate_message_tokens(msg: dict, calibrator, has_calibration: bool, model_family) -> int:
        """Estimate token count for a single conversation message."""
        tokens = 0
        content = msg.get('content', '')
        if isinstance(content, str):
            if has_calibration and calibrator:
                tokens += calibrator.estimate_tokens(content, model_family=model_family)
            else:
                tokens += len(content) // 4
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                block_type = block.get('type')
                if block_type == 'text':
                    text = block.get('text', '')
                    if has_calibration and calibrator:
                        tokens += calibrator.estimate_tokens(text, model_family=model_family)
                    else:
                        tokens += len(text) // 4
                elif block_type == 'tool_result':
                    tr_content = block.get('content', '')
                    if isinstance(tr_content, str):
                        if has_calibration and calibrator:
                            tokens += calibrator.estimate_tokens(tr_content, model_family=model_family)
                        else:
                            tokens += len(tr_content) // 4
                    elif isinstance(tr_content, list):
                        for item in tr_content:
                            if isinstance(item, str):
                                text = item
                            elif (
                                isinstance(item, dict)
                                and item.get('type') == 'text'
                            ):
                                text = item.get('text', '')
                            else:
                                continue
                            if has_calibration and calibrator:
                                tokens += calibrator.estimate_tokens(
                                    text, model_family=model_family
                                )
                            else:
                                tokens += len(text) // 4
                elif block_type == 'tool_use':
                    input_json = json.dumps(block.get('input', {}))
                    tokens += len(input_json) // 4
                elif block_type == 'thinking':
                    # Echoed reasoning is billed as input on the turn it is
                    # replayed in, so it must be estimated like any other
                    # block.  Omitting it made a thinking+tool_use turn
                    # estimate at zero while actually costing tokens, and the
                    # gap surfaced as unexplained drift in the bucketed
                    # estimate-vs-actual diagnostic below.
                    _thk = block.get('thinking', '')
                    if has_calibration and calibrator:
                        tokens += calibrator.estimate_tokens(_thk, model_family=model_family)
                    else:
                        tokens += len(_thk) // 4
        if not content and isinstance(msg.get('parts'), list):
            for part in msg['parts']:
                if not isinstance(part, dict):
                    continue
                if isinstance(part.get('text'), str):
                    _pt = part['text']
                    if has_calibration and calibrator:
                        tokens += calibrator.estimate_tokens(_pt, model_family=model_family)
                    else:
                        tokens += len(_pt) // 4
                elif isinstance(part.get('_function_call'), dict):
                    fc_json = json.dumps(part['_function_call'].get('args', {}))
                    tokens += len(fc_json) // 4
                elif isinstance(part.get('_function_response'), dict):
                    fr_resp = part['_function_response'].get('response', {})
                    fr_text = fr_resp.get('content', '') if isinstance(fr_resp, dict) else ''
                    if isinstance(fr_text, str) and fr_text:
                        if has_calibration and calibrator:
                            tokens += calibrator.estimate_tokens(fr_text, model_family=model_family)
                        else:
                            tokens += len(fr_text) // 4
        return tokens

    @staticmethod
    def _estimate_content_tokens(content, calibrator, has_calibration: bool, model_family) -> int:
        """Estimate token count for system content (string or list of blocks)."""
        tokens = 0
        if isinstance(content, str):
            if has_calibration and calibrator:
                tokens += calibrator.estimate_tokens(content, model_family=model_family)
            else:
                tokens += len(content) // 4
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get('type') == 'text':
                    text = block.get('text', '')
                    if has_calibration and calibrator:
                        tokens += calibrator.estimate_tokens(text, model_family=model_family)
                    else:
                        tokens += len(text) // 4
        return tokens

    def _record_overflow_pressure(self, conversation_id: Optional[str], error_str: str) -> None:
        """Record a context-length rejection as this turn's context pressure.

        A rejected send produces no usage event, so the pressure cache would
        keep server.py's pre-send estimate; when that estimate is low the
        tributary-fold gate sees a half-full context and the next send
        replays the same over-limit payload (mbcohn, 2026-11-02: six
        identical 1,003,527-token sends against a gate reading ~460k).
        Recording the size the provider reported makes the next rewrite
        fold.  Called from BOTH surfaces a rejection reaches: the
        non-retryable ErrorEvent a provider yields (Bedrock, the common
        case) and the exception path for providers that raise.
        """
        if not conversation_id or getattr(self, '_background_turn', False):
            return
        try:
            from app.agents.models import ModelManager
            from app.utils.handoff_prelude import record_context_overflow
            _base_limit = self.model_config.get('token_limit', 200000) if self.model_config else 200000
            _eff_limit = (
                self.model_config.get('extended_context_limit', _base_limit)
                if self.model_config and self.model_config.get('supports_extended_context')
                else _base_limit
            )
            _ceiling = (ModelManager.get_model_settings().get("max_input_tokens")
                        or _eff_limit)
            record_context_overflow(conversation_id, error_str, int(_ceiling))
        except Exception as _ov_e:  # noqa: BLE001 - bookkeeping must never break error handling
            logger.debug(f"Context-overflow pressure record skipped: {_ov_e}")

    def _record_calibration(
        self,
        iteration_usage: 'IterationUsage',
        conversation_id: Optional[str],
        conversation: list,
        system_content,
        fresh: int,
        cached: int,
        total_input: int,
        baseline_tools=None,
    ) -> None:
        """Record actual token usage for future calibration improvement."""
        try:
            # Track consecutive turns where calibration recorded nothing. Every
            # path below is an early return except the record_actual_usage call,
            # so this counter climbs while the calibrator is starving (e.g. a
            # persistently hot prompt cache making every turn a `cached > 0`
            # skip) and resets the moment a real sample lands. Warn once per
            # streak — not per turn — so a never-learning calibrator surfaces
            # without adding per-turn log noise.
            self._calib_consecutive_skips = getattr(self, '_calib_consecutive_skips', 0) + 1
            if self._calib_consecutive_skips == 25:
                logger.warning(
                    "📊 CALIBRATION: 25 consecutive turns skipped — calibrator is "
                    "not learning (check for persistent cache hits or baseline overhead)")
            # Cache-read tokens come from prior turns and can't be accurately
            # attributed to current content — skip calibration to avoid inflated
            # token counts producing impossible chars/token ratios.
            if cached > 0:
                logger.debug(f"📊 CALIBRATION: Skipping (cache hit: {cached:,} tokens from prior turns)")
                return

            from app.utils.token_calibrator import get_token_calibrator
            calibrator = get_token_calibrator()

            file_contents = self._extract_file_contents_from_messages(conversation, system_content)
            if not file_contents or total_input <= 0:
                return

            from app.agents.models import ModelManager
            model_id = ModelManager.get_model_id()
            if isinstance(model_id, dict):
                model_id = list(model_id.values())[0]

            endpoint = getattr(self, 'endpoint', None) or ziya_env("ZIYA_ENDPOINT")
            model_name = ziya_env("ZIYA_MODEL")
            model_config = ModelManager.get_model_config(endpoint, model_name)
            model_family = model_config.get('family', 'default')

            # The true input cost includes tokens written to the prompt cache.
            # Bedrock reports cache-written tokens in cache_write_tokens, NOT in
            # input_tokens, so total_input (= input + cache_read) undercounts a
            # fresh first turn where the large codebase context is cache-written.
            # Left unaccounted, the chars/token ratio inflates (e.g. 18.6) and
            # the calibrator rejects the sample as implausible, so it never
            # learns and every downstream estimate keeps undercounting. Mirror
            # _track_estimation_accuracy and fold cache_write back in.
            cache_written = iteration_usage.cache_write_tokens
            effective_input = (total_input + cache_written) if cache_written > 0 else total_input

            # effective_input includes fixed per-request overhead (MCP tool
            # schemas sent via the separate `tools` param, plus static system
            # prompt boilerplate) that has NO corresponding characters in
            # total_input_chars below (which only sums system_content +
            # conversation text, never the tools payload). Left in, the
            # chars/token ratio the calibrator checks reduces algebraically to
            # total_input_chars / effective_input — independent of the file
            # split entirely — so any turn with substantial tool-schema
            # overhead deflates the ratio below MIN_CHARS_PER_TOKEN and every
            # sample gets rejected. Subtract the known baseline overhead
            # (learned once via the baseline probe) before attributing tokens
            # to files so only genuinely content-derived tokens remain.
            from app.utils.token_calibrator import baseline_tokens_for, uncovered_system
            baseline_overhead = baseline_tokens_for(calibrator, model_family, baseline_tools)
            # If the learned baseline overhead meets or exceeds the effective
            # input, no tokens remain that can be attributed to file content.
            # Flooring to 1 here (and again on file_only_tokens below) would
            # forward a bogus 1-token sample for many KB of files, producing an
            # implausible chars/token ratio that the calibrator rejects with a
            # noisy warning. Skip recording instead.
            content_input = effective_input - baseline_overhead
            if content_input <= 0:
                logger.debug(
                    f"📊 CALIBRATION: Skipping (input {effective_input:,} <= "
                    f"baseline overhead {baseline_overhead:,}; nothing to attribute)")
                return
            effective_input = content_input

            # Derive file-only tokens by proportional character attribution:
            # estimate file content's share of total input characters.  Text
            # only: str() of a block list is its repr, so a base64 image block
            # counted as ~700k chars of "text" billed at ~1.5k tokens and the
            # whole-payload ratio (which is what every sample carries, since
            # the split cancels) came out ~5x high (13.4 learned for opus-5-5).
            from app.utils.token_calibrator import payload_text_chars
            file_chars = sum(len(c) for c in file_contents.values())
            # The baseline already holds the tokens of the system template,
            # so its characters are left out of the split as well.
            total_input_chars = max(1, payload_text_chars(
                uncovered_system(system_content, baseline_overhead), conversation))
            file_only_tokens = int(effective_input * (file_chars / total_input_chars))

            # Pre-validate before handing the sample to the calibrator.
            # Flooring file_only_tokens to 1 (the old max(1, ...) behaviour)
            # manufactured samples like "26,716 chars / 1 token" whenever the
            # proportional attribution rounded down to zero — the calibrator
            # then rejected them with a noisy WARNING. Skip such samples quietly
            # here so they never reach the calibrator.
            if file_only_tokens <= 0:
                logger.debug(
                    f"📊 CALIBRATION: Skipping ({file_chars:,} file chars attributed "
                    f"0 tokens from {effective_input:,} effective input)")
                return
            implied_ratio = file_chars / file_only_tokens
            _lo, _hi = calibrator.plausible_band(str(model_id))
            if not (_lo <= implied_ratio <= _hi):
                logger.debug(
                    f"📊 CALIBRATION: Skipping implausible ratio {implied_ratio:.3f} "
                    f"({file_chars:,} chars / {file_only_tokens:,} tokens)")
                return

            calibrator.record_actual_usage(
                conversation_id=conversation_id,
                file_contents=file_contents,
                actual_tokens=file_only_tokens,
                model_id=str(model_id),
                model_family=model_family,
            )
            self._calib_consecutive_skips = 0
            logger.debug(f"📊 CALIBRATION: Recorded {len(file_contents)} files for {model_family}")
        except (ImportError, KeyError, AttributeError, OSError, ValueError) as calib_error:
            logger.error(f"📊 CALIBRATION ERROR: {calib_error}")

    async def stream_with_tools(self, messages: List[Dict[str, Any]], tools: Optional[List] = None, conversation_id: Optional[str] = None, project_root: Optional[str] = None, is_delegate: bool = False, extra_tools: Optional[List] = None, cancel_event: Optional[asyncio.Event] = None, tool_allowlist: Optional[List[str]] = None, interactive: bool = False, tool_denylist: Optional[List[str]] = None, unattended: bool = False, feedback_key: Optional[str] = None, hold_for_diff_apply: bool = False) -> AsyncGenerator[Dict[str, Any], None]:
        """Public entry point — wraps _stream_with_tools_impl with refcounted
        cleanup of the shared per-conversation pending-feedback list (see
        app.server.pending_feedback_lists).  Multiple concurrent generators
        for the same conversation_id (e.g. the primary stream plus a
        diff-validation retry) each bind to the SAME list so feedback capture
        and delivery are decoupled from which generator's monitor won the
        race; this wrapper ensures the shared entry is dropped once the last
        concurrent generator for that conversation_id exits, rather than
        leaking one empty list per conversation for the life of the server.
        No `await` in the `finally` — safe even during GeneratorExit teardown.

        Cancellation instrumentation: CancelledError bypasses the in-loop
        `except Exception`, so without this handler a cancelled turn leaves no
        trace here. Logged at WARNING (not ERROR) because it has legitimate
        origins — user cancellation and SSE client/proxy disconnect both
        cancel the response task. It is a clue to correlate, not a fault by
        itself.

        GeneratorExit is deliberately NOT logged: the CLI consumer breaks out
        of its `async for` on the `stream_end` chunk (app/cli.py:2128-2129),
        which abandons this generator and raises GeneratorExit at the
        suspended yield above. It therefore fires on every NORMAL turn and
        means the opposite of a silent exit — an earlier revision of this
        handler logged it at ERROR with the false claim "No stream_end was
        emitted", firing on successful turns and burying the real signal.

        The feedback monitor task is cancelled HERE, not in the impl.  The
        impl's own cancel sites all sit on explicit return paths after the
        iteration loop; a consumer that breaks on ``stream_end`` (the CLI,
        task_executor) abandons the impl at a yield inside the loop and
        reaches none of them, so each task-card iteration left one monitor
        polling forever -- 46 of them in the sweep run cli-695c6e36c9f8.
        ``_monitor`` is a one-slot holder the impl fills when it creates the
        task; ``Task.cancel()`` is synchronous, so the finally stays await-free.

        ``feedback_key`` names the pending-feedback list (and the server
        feedback queue) this generator drains.  It defaults to
        ``conversation_id`` (chat: one list per conversation).  Task Card
        runs pass a per-block/iteration key (app/utils/task_steer.steer_key)
        while keeping ``conversation_id=run_id`` for the context tools,
        because every task in a run shares the run id and a note enqueued
        under it would reach whichever parallel iteration drained first.
        """
        _fb_key = feedback_key or conversation_id
        if _fb_key:
            from app.server import (
                pending_feedback_lists, pending_feedback_refcounts, last_generator_exit,
            )
            pending_feedback_refcounts[_fb_key] = (
                pending_feedback_refcounts.get(_fb_key, 0) + 1)
        _monitor: List[Optional[asyncio.Task]] = [None]
        try:
            async for chunk in self._stream_with_tools_impl(
                messages, tools=tools, conversation_id=conversation_id,
                project_root=project_root, is_delegate=is_delegate,
                extra_tools=extra_tools, cancel_event=cancel_event,
                tool_allowlist=tool_allowlist, interactive=interactive,
                tool_denylist=tool_denylist,
                unattended=unattended,
                feedback_key=_fb_key,
                hold_for_diff_apply=hold_for_diff_apply,
                _monitor_holder=_monitor,
            ):
                yield chunk
        except asyncio.CancelledError:
            # Do NOT swallow: re-raise after logging so cancellation semantics
            # are unchanged. This is observability only.
            logger.warning(
                "STREAM_CANCELLED: CancelledError propagated out of the tool "
                "loop (conversation_id=%s). Expected on user cancellation or "
                "client disconnect; correlate with the preceding iteration "
                "log to tell those apart from an unintended cancellation.",
                conversation_id,
            )
            raise
        finally:
            _mt = _monitor[0]
            if _mt is not None and not _mt.done():
                _mt.cancel()
            if _fb_key:
                pending_feedback_refcounts[_fb_key] -= 1
                if pending_feedback_refcounts[_fb_key] <= 0:
                    # Boundary for discard_stale_feedback: queue items
                    # stamped before this instant were aimed at this (now
                    # finished) turn; later ones belong to the next.
                    last_generator_exit[_fb_key] = time.monotonic()
                    _lst = pending_feedback_lists.get(_fb_key)
                    if _lst is not None and not _lst:
                        pending_feedback_lists.pop(_fb_key, None)
                    pending_feedback_refcounts.pop(_fb_key, None)

    async def _stream_with_tools_impl(self, messages: List[Dict[str, Any]], tools: Optional[List] = None, conversation_id: Optional[str] = None, project_root: Optional[str] = None, is_delegate: bool = False, extra_tools: Optional[List] = None, cancel_event: Optional[asyncio.Event] = None, tool_allowlist: Optional[List[str]] = None, interactive: bool = False, tool_denylist: Optional[List[str]] = None, unattended: bool = False, feedback_key: Optional[str] = None, hold_for_diff_apply: bool = False, _monitor_holder: Optional[List[Optional[asyncio.Task]]] = None) -> AsyncGenerator[Dict[str, Any], None]:
        # Re-assert the request-scoped project root into THIS task's context.
        #
        # An async generator borrows the caller's context on each __anext__ --
        # it has none of its own -- and server._keepalive_wrapper drives
        # stream_chunks via asyncio.ensure_future(_next()) once per step, which
        # copies the context. So set_project_root() in stream_chunks lands in
        # the copy owned by the task that ran up to the FIRST yield, and every
        # later step reads the unset default.
        #
        # That split is why the system prompt showed the correct project (built
        # before the first yield) while tool dispatch did not: workspace_path
        # resolved to None in MCPManager.call_tool, the workspace-routing gate
        # was skipped, and shell commands ran in the global client whose
        # subprocess cwd is the server's launch directory. Observed as `pwd`
        # reporting a different project than the one the tab had selected.
        if project_root:
            from app.context import set_project_root
            set_project_root(project_root)

        # --- Concurrent feedback monitor ---
        # Instead of relying solely on discrete polling points, run a
        # background task that continuously drains the feedback queue and
        # deposits messages into a thread-safe list.  The main loop picks
        # them up on every iteration / tool boundary without risk of
        # missing messages that arrive during long tool executions.
        # Shared per-conversation staging list (see pending_feedback_lists in
        # app.server): every concurrent generator for this conversation_id
        # binds the SAME list here, so whichever generator's monitor captures
        # an item, the generator currently delivering (its pre-end drain) sees
        # it — capture-closure and delivery-closure are decoupled.  Falls back
        # to a private list when there's no conversation_id (CLI one-shot,
        # delegate) where no cross-generator sharing is possible anyway.
        # ``_fb_key`` selects WHICH list (see stream_with_tools): the
        # conversation's by default, a per-block key for task runs.
        _fb_key = feedback_key or conversation_id
        # A background turn (app/utils/background_turn.py) runs beside the
        # conversation's own turn and leaves the records that turn keeps by
        # conversation id alone.
        from app.utils import background_turn as _bg_turn
        self._background_turn = _bg_turn.owns_key(feedback_key, conversation_id)
        if _fb_key:
            from app.server import pending_feedback_lists
            _pending_feedback: List[dict] = pending_feedback_lists.setdefault(
                _fb_key, [])
        else:
            _pending_feedback = []
        _feedback_monitor_task: Optional[asyncio.Task] = None

        async def _feedback_monitor(conv_id: str):
            """Background coroutine that drains the shared feedback queue."""
            try:
                from app.server import (
                    get_feedback_queue, feedback_queues,
                    active_feedback_connections,
                )
                while True:
                    try:
                        # Re-fetch every loop — the shared per-conversation
                        # queue is created lazily and may be replaced after a
                        # cleanup + client reconnect.  Holding a reference
                        # captured once would strand messages in the new queue.
                        # This also replaces the old conns[0] lookup, which
                        # lost feedback whenever the first socket died with
                        # undelivered items in its private queue.
                        queue = get_feedback_queue(conv_id)

                        # Block for up to 1s, then loop to re-check cancellation
                        try:
                            data = await asyncio.wait_for(queue.get(), timeout=1.0)
                        except asyncio.TimeoutError:
                            continue

                        if data.get('type') == 'interrupt':
                            _pending_feedback.append({'type': 'interrupt'})
                            logger.info(f"🔄 FEEDBACK_MONITOR: Captured interrupt for {conv_id}")
                        elif data.get('type') == 'tool_feedback':
                            msg = data.get('message', '')
                            # The sender's id rides along so the delivery ack
                            # can name the message instead of an 80-char preview.
                            _pending_feedback.append({'type': 'feedback', 'message': msg,
                                                      'feedback_id': data.get('feedback_id', '')})
                            logger.info(f"🔄 FEEDBACK_MONITOR: Captured feedback for {conv_id}: {msg[:60]}")

                            # Best-effort ack over every live socket for this
                            # conversation — the sender may be any of them,
                            # and a dead socket must not block the ack to a
                            # live one.
                            for conn in list(active_feedback_connections.get(conv_id, [])):
                                try:
                                    ws = conn.get('websocket')
                                    if ws:
                                        await ws.send_json({
                                            'type': 'feedback_status',
                                            'status': 'queued',
                                            'conversation_id': conv_id,
                                            'feedback_id': data.get('feedback_id', ''),
                                            'message': msg[:80],
                                        })
                                except (OSError, RuntimeError, ConnectionError) as ack_err:
                                    logger.debug(f"Could not send feedback ack: {ack_err}")
                    except asyncio.CancelledError:
                        raise
                    except (OSError, RuntimeError, asyncio.QueueEmpty, KeyError) as inner_err:
                        logger.debug(f"Feedback monitor inner error: {inner_err}")
                        await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                logger.debug(f"🔄 FEEDBACK_MONITOR: Stopped for {conv_id}")
                # NOTE: _pending_feedback is now the shared per-conversation
                # list (app.server.pending_feedback_lists), so undrained items
                # are NOT lost when this monitor's generator ends — a concurrent
                # or later generator for the same conversation drains the same
                # list.  The old requeue-to-asyncio.Queue dance (and its
                # capture→drain shape re-normalization) is therefore removed;
                # requeuing here would race a concurrent generator mid-drain.
                # Don't leak queues for conversations that never had (or no
                # longer have) a feedback WebSocket: drop the shared queue
                # if it's empty and no sockets remain.
                try:
                    if not active_feedback_connections.get(conv_id):
                        q = feedback_queues.get(conv_id)
                        if q is not None and q.empty():
                            del feedback_queues[conv_id]
                except (KeyError, NameError):
                    pass

        # Shared stop classification.  Bound once here so every drain point in
        # this function uses the SAME rule: the six sites previously each
        # inlined a substring scan, which drifted (one checked 'interrupt',
        # another didn't) and mis-fired on redirection like "stop reading that
        # file and check the tests instead".
        from app.utils.feedback_directives import (
            delivered_feedback_ids, is_stop_directive, is_stop_feedback)

        def _drain_pending_feedback() -> List[dict]:
            """Atomically drain all pending feedback messages."""
            if not _pending_feedback:
                return []
            drained = _pending_feedback.copy()
            _pending_feedback.clear()
            return drained

        async def _poll_for_feedback(total_seconds: float, poll_interval: float = 0.3) -> List[dict]:
            """Poll _pending_feedback for up to *total_seconds*, checking
            every *poll_interval*, returning as soon as something arrives.

            Replaces a single fixed-length sleep-then-drain: under event-loop
            contention (many concurrent streams) or host memory pressure, the
            WebSocket → shared asyncio.Queue → _feedback_monitor round trip
            can take far longer than a short fixed window, and a one-shot
            check has no way to catch a delivery that lands 50ms after it
            gave up. Polling in small increments both catches a late arrival
            without waiting the full budget when feedback shows up early, and
            tolerates a much longer overall budget without the caller stalling
            for that whole duration on the common case (no feedback at all —
            still costs the full budget when nothing arrives, but that path
            already only runs once per turn ending, not per iteration).
            """
            elapsed = 0.0
            while elapsed < total_seconds:
                drained = _drain_pending_feedback()
                if drained:
                    return drained
                step = min(poll_interval, total_seconds - elapsed)
                await asyncio.sleep(step)
                elapsed += step
            return _drain_pending_feedback()

        # Initialize streaming metrics
        stream_metrics = {
            'events_sent': 0,
            'bytes_sent': 0,
            'chunk_sizes': [],
            'start_time': time.time()
        }
        
        def track_yield(event_data):
            """Track metrics for yielded events"""
            # SDO-183: Strip hidden characters from model output before sending
            # to the user, preventing exfiltration via Unicode tag smuggling.
            if isinstance(event_data, dict):
                content = event_data.get('content')
                if isinstance(content, str):
                    from app.mcp.response_validator import sanitize_text
                    event_data['content'] = sanitize_text(content)

            chunk_size = len(json.dumps(event_data))
            stream_metrics['events_sent'] += 1
            stream_metrics['bytes_sent'] += chunk_size
            # Keep only the last 100 chunk sizes to avoid unbounded list growth
            chunk_sizes = stream_metrics['chunk_sizes']
            chunk_sizes.append(chunk_size)
            if len(chunk_sizes) > 100:
                del chunk_sizes[:len(chunk_sizes) - 100]
            
            if stream_metrics['events_sent'] % 100 == 0:
                logger.debug(f"📊 Stream metrics: {stream_metrics['events_sent']} events, "
                           f"{stream_metrics['bytes_sent']} bytes, "
                           f"avg={stream_metrics['bytes_sent']/stream_metrics['events_sent']:.2f}")
            return event_data
        
        # Set the request-scoped conversation_id ContextVar.  The web path
        # sets this in server.stream_chunks, but other callers (CLI, delegate
        # agents) reach stream_with_tools directly — without this, code that
        # resolves the conversation via app.context (bead storage, memory
        # attribution) silently fails for those callers.
        if conversation_id:
            try:
                from app.context import set_conversation_id
                set_conversation_id(conversation_id)
            except ImportError:
                pass

        # Extended context handling for sonnet4.5
        if conversation_id:
            logger.debug(f"🔍 EXTENDED_CONTEXT: Processing conversation_id = {conversation_id}")
            # Set conversation_id in custom_bedrock module global so CustomBedrockClient can use it
            try:
                import app.utils.custom_bedrock as custom_bedrock_module
                custom_bedrock_module._current_conversation_id = conversation_id
                logger.debug(f"🔍 EXTENDED_CONTEXT: Set module global conversation_id")
            except (ImportError, AttributeError) as e:
                logger.warning(f"🔍 EXTENDED_CONTEXT: Could not set conversation_id: {e}")
        
        # Load and prepare tools
        # MCP servers loaded by load_server_tools during this turn (the loader
        # writes the chat record; this only decides whether to rebuild).
        _mcp_loaded_this_turn: set = set()
        all_tools, bedrock_tools, builtin_tool_names, internal_tool_names, optional_only_tools = await self._load_and_prepare_tools(
            extra_tools, tool_allowlist=tool_allowlist,
            messages=messages, project_root=project_root, conversation_id=conversation_id,
            tool_denylist=tool_denylist,
            unattended=unattended,
        )
        from app.mcp.enhanced_tools import DirectMCPTool
        from app.mcp.manager import get_mcp_manager
        mcp_manager = get_mcp_manager()

        # F-010: reset the per-turn tool-call ceiling at the start of every
        # turn so the circuit breaker bounds a single runaway burst rather
        # than lifetime usage (which would lock long conversations out).
        # A background turn is counted under its own key (app/tool_execution.py)
        # and resets that key; the conversation's own turn's count is left alone.
        if conversation_id and hasattr(mcp_manager, "reset_turn_tool_count"):
            mcp_manager.reset_turn_tool_count(
                _fb_key if self._background_turn else conversation_id)

        # Build conversation from messages, on the turn pool: every message
        # goes through the garbled-text sanitizer, pure Python at about
        # 116 ms per MB of history, which on the event loop held every
        # other request at the start of each turn (stall report of 2026-12-06).
        from app.utils.turn_executor import run_on_turn_executor
        conversation, system_content = await run_on_turn_executor(
            self._build_conversation_from_messages, messages)
        logger.debug(f"🔍 STREAMING_TOOL_EXECUTOR: Built conversation with {len(conversation)} messages")

        # Applies made since the model's last turn (app/utils/apply_ledger.py).
        # A diff applied after its turn ended reached nobody, so the model
        # could not tell "applied" from "still waiting".  Same opt-in as the
        # diff-apply hold below: only the web chat has Apply buttons.
        if hold_for_diff_apply and conversation_id and not unattended and not is_delegate:
            try:
                from app.utils import apply_ledger as _al_turn
                _apply_note = _al_turn.begin_turn(conversation_id, conversation)
                if _apply_note:
                    logger.info("⧗ DIFF_APPLY_NOTE: told the model about applies since its last turn "
                                "(%d line(s))", _apply_note.count("\n"))
            except Exception as _al_err:  # noqa: BLE001 -- a status note must never break a turn
                logger.debug(f"apply status note skipped: {_al_err!r}")

        # Iterative execution with proper tool result handling
        recent_commands = []  # Track recent commands to prevent duplicates
        using_extended_context = False  # Track if we've enabled extended context
        consecutive_empty_tool_calls = 0  # Track empty tool calls to break loops
        # Cross-iteration repeat-block tracking. The per-call repetitive guard
        # (_is_repetitive_call) refuses a call but cannot end the loop — the
        # model just retries the block next iteration. This counter persists
        # ACROSS iterations and drives a stop-and-summarize recovery injection.
        consecutive_blocked_calls = 0
        # One-read-per-message tracker (app/utils/serial_reads_nudge.py).  The
        # batch runner overlaps reads issued in the same message; this notes,
        # in the tool-result turn, when the model keeps issuing them one per
        # message instead.  Per stream so the streak spans iterations.
        from app.utils.serial_reads_nudge import SerialReadTracker
        _serial_reads = SerialReadTracker()
        
        # Intelligent throttle backoff state
        throttle_state = {
            'retry_count': 0,
            'max_retries': 5,
            # Credential waits in a row (_hold_for_credentials).
            'auth_waits': 0,
            # Separate budget for "Model produced invalid sequence" (see
            # _classify_and_handle_error): one re-sample covers a glitch.
            'model_output_retries': 0,
            'max_model_output_retries': 1,
            'base_delay': 2,
            'last_cache_efficiency': 0.0,
            'cache_working': None,  # None=unknown, True=working, False=broken
            'output_tokens_reduction_factor': 1.0,
            'max_output_tokens_override': None,
        }
        
        # Adaptive inter-tool delay — sliding window that collapses toward
        # 0.1s when things are smooth and grows when throttling is detected.
        inter_tool_delay = {
            'current': 0.1,      # Starting delay (seconds) — minimal, grows on throttle
            'min': 0.1,          # Floor — never go below this
            'max': 3.0,          # Ceiling — cap even under heavy throttling
            'decay_factor': 0.6, # Multiply by this on each success (shrinks fast)
            'growth_factor': 2.5,# Multiply by this on each throttle (grows fast)
            'last_was_throttled': False,
        }

        # Track cumulative usage across all iterations
        cumulative_usage = IterationUsage()
        iteration_usages: List[IterationUsage] = []
        
        # Check if baseline needs to be established
        # Only run baseline if:
        # 1. We have calibration loaded
        # 2. The baseline for this model family is NOT already established
        # 3. This is the first iteration of the first request
        should_establish_baseline = False
        if conversation_id and system_content:
            try:
                from app.utils.token_calibrator import get_token_calibrator
                calibrator = get_token_calibrator()
                
                from app.agents.models import ModelManager
                endpoint = getattr(self, 'endpoint', None) or ziya_env("ZIYA_ENDPOINT")
                model_name = ziya_env("ZIYA_MODEL")
                model_config = ModelManager.get_model_config(endpoint, model_name)
                model_family = model_config.get('family', 'claude')
                
                # Probe only for a tool set that has not been measured.  One
                # measured before is restored from the calibrator: conversations
                # with different tool sets share the family's baseline, and
                # each used to invalidate the other's and probe again.
                from app.utils.mcp_ondemand import in_context_tools
                _in_context_tools = in_context_tools(bedrock_tools)
                # The usage handler reads this stream's baseline by tool set:
                # the family's current figure may be another stream's.
                throttle_state['baseline_tools'] = _in_context_tools
                should_establish_baseline = not calibrator.recall_baseline(
                    model_family, _in_context_tools)
            except (ImportError, KeyError, AttributeError) as e:
                logger.debug(f"Could not check baseline status: {e}")
        
        hallucination_retries = 0

        # Start the concurrent feedback monitor
        if _fb_key:
            _feedback_monitor_task = asyncio.create_task(_feedback_monitor(_fb_key))
            # Hand the task to stream_with_tools, whose finally is the only
            # exit path a stream_end-breaking consumer reaches (see there).
            if _monitor_holder is not None:
                _monitor_holder[0] = _feedback_monitor_task
            logger.debug(f"🔄 FEEDBACK_MONITOR: Started for {_fb_key}")

        # Guard: provider must be available
        if self.provider is None:
            yield {'type': 'error', 'content': 'LLM provider failed to initialize. Check endpoint configuration and credentials.'}
            yield {'type': 'stream_end'}
            if _feedback_monitor_task:
                _feedback_monitor_task.cancel()
            return

        # Interactive prompts get a tighter budget than batch work: a human is
        # waiting on the result, so running hundreds of tool calls is a worse
        # outcome than stopping early with a summary. `ziya task`, Task Cards,
        # goals and delegates are unattended and keep the full batch budget.
        #
        # The two limits are independent: each mode reads only its own variable,
        # so raising one never moves the other.
        _budget_var = ("ZIYA_MAX_TOOL_ITERATIONS_INTERACTIVE" if interactive
                       else "ZIYA_MAX_TOOL_ITERATIONS")
        max_iterations = ziya_env(_budget_var)
        logger.debug(f"🔁 ITERATION_BUDGET: {_budget_var}={max_iterations} (interactive={interactive})")
        # Counts iterations that ended with text-only output (no tools, no
        # structured blocks) where the heuristic would otherwise have called
        # the response "complete". Biased toward granting an extra cycle so
        # announced-but-unexecuted intent ("Let me check X...") gets a chance
        # to actually run. Bounded to avoid infinite text-only loops when the
        # model legitimately has nothing more to do.  Reset whenever tools
        # execute (see the tools_executed_this_iteration branch): the budget
        # bounds CONSECUTIVE no-progress rounds, not the whole stream.  Without
        # the reset, one empty-after-tools nudge spent early in a long tool
        # loop left the recovery path closed for every later empty completion
        # in that stream (observed live at iteration 48 of a 48-round run).
        textonly_grace_used = 0

        # Proportional budget notices already emitted this turn. Each tier
        # fires at most once; without this a single tier would re-fire on
        # every subsequent iteration once its threshold is crossed.
        _pct_warnings_fired = set()

        def _grace_probe(branch: str, *, says_continue: bool, decider: str = "phrase"):
            # Instrumentation only — does NOT influence the decision. Logs what
            # the active decider (English phrase heuristic for the text-grace
            # branches, structural _prev_is_tool_result for the empty branch)
            # decided vs. what the model's own stop_reason would say, so the
            # next occurrence can be graded by grepping 🔬 GRACE_PROBE.
            # stop_reason is NOT uniformly normalized
            # across providers (anthropic_direct/google_direct hardcode
            # 'end_turn'; openai_direct emits raw 'length'/'stop'/'tool_calls'),
            # so map both vocabularies to a single interpretation here.
            raw = last_stop_reason
            _cut = {'max_tokens', 'length'}
            _act = {'tool_use', 'tool_calls'}
            if raw in _cut:
                sr_says = 'continue(cutoff)'
            elif raw in _act:
                sr_says = 'continue(tool)'
            else:
                sr_says = 'end'  # end_turn, stop, stop_sequence, None
            logger.info(
                "🔬 GRACE_PROBE[%s] decider=%s→%s stop_reason=%r→%s agree=%s",
                branch, decider, 'continue' if says_continue else 'end',
                raw, sr_says, (says_continue == sr_says.startswith('continue')),
            )

        # Separate, tightly-bounded budget for the case where the model returns
        # a completely empty completion (no text, no tools, zero usage tokens)
        # on the first turn after a normal user message — a transient provider
        # hiccup that otherwise surfaces as an "errored" empty bubble in the UI.
        empty_completion_retry_used = 0
        # Output-cap hits that delivered nothing (no text, no complete tool
        # call). Not transient, so not charged to the retry budget above: one
        # corrective note, then the turn ends visibly. Reset on clean tool
        # progress, so it bounds CONSECUTIVE oversize failures only.
        oversized_output_used = 0
        # Refusal-recovery ladder state: 0 = untried, 1 = file context
        # dropped, 2 = older history compacted. Each rung retries once with a
        # smaller payload; see the refusal branch in the iteration loop.
        refusal_rungs_used = 0
        # Reduced requests the ladder actually sent; the refusal record
        # reports it (a rung that found nothing to remove sends none).
        refusal_retries_sent = 0
        # Retries for a request rejected with "Invalid signature in thinking
        # block": the echoed thinking is removed and the request re-sent
        # (app/utils/thinking_signature.py).  Each needs blocks to remove, so
        # a second rejection of the same request ends the turn; the cap only
        # bounds a turn that keeps producing and invalidating new blocks.
        thinking_signature_retries = 0
        # Fingerprint of the tools array the previous request of this turn
        # was sent with: signed thinking is bound to it too.
        _thinking_tools_fp = None
        # Non-prefill incomplete-code-block continuation (step 2). The stall
        # counter bounds only *unproductive* rounds: it resets to 0 whenever a
        # round makes progress (new fence transitions vs. the prior round, OR a
        # large output), so a genuine multi-round diff is effectively unbounded
        # while a wedged-open fence with no output gives up after the cap.
        # prev_fence_transitions snapshots the tracker's monotonic counter at
        # the previous block_continue round to detect per-round progress.
        block_continue_stalls = 0
        prev_fence_transitions = 0
        _BLOCK_CONTINUE_BIG_OUTPUT = 8000  # chars; large round = progress hedge
        # Non-prefill intent continuation (reset-on-progress). intent_stalls
        # counts CONSECUTIVE intent-continues with no tool work between them;
        # tools_since_intent_continue is the progress signal that resets it.
        # This lets intent → work → intent → work continue unbounded while a
        # pure narration loop (intent → intent → intent) gives up at the cap.
        intent_stalls = 0
        tools_since_intent_continue = False
        # Research-rigor gate (app/utils/research_gate.py): rounds and stalls
        # for this turn.  Unused unless the turn has a non-default rigor.
        _research_gate_state = GateState()
        # Read-only calls started before message end (app/utils/tool_prestart.py);
        # one prestarter per iteration, reaped when the next attempt starts.
        _prestart = None
        # Diff-apply hold (design/await-diff-apply.md).  Only the web chat
        # opts in: it is the one surface with Apply buttons.  Apply results
        # count after ``_dw_since``; diffs count in the assistant turns
        # appended after ``_dw_conv_start`` plus the current response.
        # ``_dw_bounds``: conversation offsets where a user reply ended a
        # wait.  The reply does not drop the diffs before it; they stay
        # expected unless the same file is diffed again after it.
        _dw_since = None
        _dw_conv_start = 0
        _dw_bounds = []
        _dw_note = None
        if hold_for_diff_apply and conversation_id and not unattended and not is_delegate:
            from app.utils import apply_ledger as _apply_ledger
            _dw_since = _apply_ledger.current_seq()
            _dw_conv_start = len(conversation)
        for iteration in range(max_iterations):
            logger.debug(f"🔍 ITERATION_START: Beginning iteration {iteration}")
            # Check for user-requested cancellation before making a new LLM call.
            # Catches ^C that arrived during tool execution in the prior iteration.
            if cancel_event is not None and cancel_event.is_set():
                logger.debug("stream_with_tools: cancel_event set, stopping before LLM call")
                return
            # Priority gate (app/utils/priority_hold.py): while another
            # conversation has priority this turn makes no model call.  What
            # is already in flight was not cut off; the turn waits here and
            # carries on from this point on release.
            from app.utils import priority_hold as _priority_hold
            async for _held_chunk in _priority_hold.wait(
                    conversation_id, key=_fb_key,
                    cancelled=lambda: cancel_event is not None and cancel_event.is_set()):
                yield _held_chunk
            if cancel_event is not None and cancel_event.is_set():
                return
            hallucination_this_iteration = False
            parrot_match_this_iteration: Optional[Dict[str, Any]] = None
            
            # Suppress verbose iteration logs in chat mode
            chat_mode = ziya_env("ZIYA_MODE") == 'chat'
            if chat_mode and iteration > 0:
                # Only log errors in chat mode after first iteration
                pass

            # BASELINE ESTABLISHMENT: Only once per model family
            # One turn per model family holds the probe; a turn that does not
            # get the claim skips it and uses the result the holder saves.
            _baseline_claimed = False
            if should_establish_baseline:
                should_establish_baseline = False  # Only run once
                from app.utils import baseline_single_flight as _bsf
                _baseline_claimed = _bsf.try_claim(model_family)
                if not _baseline_claimed:
                    logger.info(f"📊 BASELINE: probe for {model_family} already in flight "
                                f"on another turn, skipping")
            if _baseline_claimed:
                logger.info(f"📊 BASELINE: Establishing baseline for {model_family} (first time)")

                try:
                    # Deferred (within-reach) tools are held out of context by
                    # the provider; measure and key the baseline without them.
                    from app.utils.mcp_ondemand import in_context_tools
                    _baseline_tools = in_context_tools(bedrock_tools)
                    mcp_tool_count = len(_baseline_tools)

                    # Baseline measures FRAMEWORK overhead (tools + system
                    # template), not the per-request file context: swap the
                    # codebase section for a placeholder before measuring.
                    # Without the strip the whole codebase lands in the
                    # persisted baseline AND is estimated again as
                    # system_tokens on every request (est ≈ 2x actual).
                    # One definition, shared with the estimator
                    # (token_calibrator.uncovered_system), so they cannot drift.
                    from app.utils.token_calibrator import framework_system_text
                    baseline_system_text = framework_system_text(system_content)
                    logger.info(f"📊 BASELINE: {len(baseline_system_text):,} chars, {mcp_tool_count} tools")

                    # The provider owns how (and whether) its backend can be
                    # asked; this layer only persists the answer. A None means
                    # "can't measure" (OpenAI-compatible and Converse families
                    # on Bedrock, Google, OpenAI direct) and we estimate.
                    baseline_tokens = None
                    if self.provider is not None:
                        _measure = self.provider.measure_baseline_tokens
                        baseline_tokens = await asyncio.get_event_loop().run_in_executor(
                            None,
                            lambda: _measure(baseline_system_text, _baseline_tools),
                        )

                    if baseline_tokens:
                        _baseline_src = "provider measurement"
                    else:
                        tool_json_size = len(json.dumps(_baseline_tools)) if _baseline_tools else 0
                        # Tool definitions are re-rendered by the backend;
                        # ~2.5x raw JSON is a reasonable upper-middle guess.
                        estimated_tool_tokens = int(tool_json_size * 2.5 / 3.5)
                        estimated_sys_tokens = int(len(baseline_system_text) / 3.5)
                        baseline_tokens = estimated_tool_tokens + estimated_sys_tokens
                        _baseline_src = f"estimated (tools: {estimated_tool_tokens:,}, system: {estimated_sys_tokens:,})"

                    calibrator.baseline_overhead_tokens[model_family] = baseline_tokens
                    calibrator.baselines_measured.add(model_family)
                    calibrator.baseline_tool_counts[model_family] = mcp_tool_count
                    calibrator.record_baseline_tool_names(model_family, _baseline_tools)
                    # Kept per tool set, so a turn with this set does not
                    # probe again after another set has replaced the figure.
                    calibrator.remember_baseline(model_family, _baseline_tools, baseline_tokens)
                    # Off the event loop: the save is a synchronous file write
                    # and this runs inside the stream (see token_calibrator).
                    calibrator.request_save()
                    if not chat_mode:
                        logger.info(f"✅ BASELINE: {baseline_tokens:,} tokens via {_baseline_src} "
                                    f"({len(baseline_system_text):,} chars, {mcp_tool_count} tools)")
                except Exception as e:
                    # Providers swallow their own backend errors; this is the
                    # last line. A failed calibration must never abort the
                    # user's request — the narrow tuple that used to live here
                    # let botocore's ValidationException kill the stream.
                    logger.warning(f"📊 BASELINE: Establishment failed (will retry next time): {e}")
                finally:
                    _bsf.release(model_family)

            # WARNING: Approaching iteration limit - notify model to wrap up
            iterations_remaining = max_iterations - iteration
            warning_message = None

            if iterations_remaining == 5:
                warning_message = (
                    "\n\n⚠️ **Iteration Limit Notice:** You have 5 iterations remaining in this cycle. "
                    "Please begin wrapping up your current discovery and prepare to summarize your findings.\n\n"
                )
                logger.warning(f"🔔 ITERATION_WARNING: 5 iterations remaining, notifying model")
            elif iterations_remaining == 2:
                warning_message = (
                    "\n\n⚠️ **Iteration Limit Warning:** You have only 2 iterations remaining in this cycle. "
                    "Please conclude your current work and provide a summary of what you've discovered. "
                    "Focus on completing your current task rather than starting new explorations.\n\n"
                )
                logger.warning(f"🔔 ITERATION_WARNING: 2 iterations remaining, notifying model")
            elif iterations_remaining == 1:
                warning_message = (
                    "\n\n🚨 **FINAL ITERATION:** This is your last iteration in this cycle. "
                    "You must provide your final response now. Summarize what you've accomplished and "
                    "any remaining recommendations. Do not attempt to use tools in this iteration.\n\n"
                )
                logger.warning(f"🔔 ITERATION_WARNING: Final iteration, notifying model")
            elif iterations_remaining > 5 and max_iterations > 0:
                # Proportional tier. The absolute 5/2/1 countdown above owns the
                # endgame; this tier only covers the run-up to it, so at small
                # caps (where 75% can already be inside the countdown window)
                # the two never both fire on the same iteration.
                _consumed = iteration / max_iterations
                _crossed = [p for p in (0.75, 0.90, 0.95, 0.99)
                            if _consumed >= p and p not in _pct_warnings_fired]
                if _crossed:
                    _pct = max(_crossed)
                    # Mark every crossed tier, not just the one being reported,
                    # so a coarse step never re-reports a tier already passed.
                    _pct_warnings_fired.update(_crossed)
                    _guidance = {
                        0.75: "Consider narrowing your remaining investigation to what matters most.",
                        0.90: "Prioritize finishing current work over opening new lines of investigation.",
                        0.95: "Stop opening new investigations and begin consolidating your findings.",
                        0.99: "Finish now and summarize; you are nearly out of budget.",
                    }[_pct]
                    warning_message = (
                        f"\n\n⚠️ **Iteration Budget:** You have used {int(_pct * 100)}% of this "
                        f"cycle's iteration budget ({iteration} of {max_iterations}); "
                        f"{iterations_remaining} remain. {_guidance}\n\n"
                    )
                    logger.warning(
                        f"🔔 ITERATION_WARNING: {int(_pct * 100)}% of budget consumed "
                        f"({iteration}/{max_iterations}), notifying model"
                    )
            
            # The iteration warnings above are shown to the MODEL only.
            # Streamed as text they were persisted in the reply and replayed
            # in later turns with numbers that were no longer true.
            model_message = warning_message

            # Automatic handoff (app/utils/auto_handoff.py): a server-started
            # turn nearing its context limit is told to write its handoff
            # draft, then ended here and continued in a fresh conversation
            # that takes over its role.  A no-op for a turn a browser sent.
            from app.utils import auto_handoff
            _auto_step = await auto_handoff.at_iteration(
                conversation_id, iteration, background=self._background_turn)
            if _auto_step.action == 'handoff':
                yield track_yield({'type': 'text', 'content': _auto_step.text})
                yield track_yield({'type': 'stream_end'})
                if _feedback_monitor_task:
                    _feedback_monitor_task.cancel()
                return
            if _auto_step.notice:
                model_message = (f"{model_message.strip()}\n\n{_auto_step.notice}"
                                 if model_message else _auto_step.notice)

            # Inject warning message into conversation if needed
            if model_message:
                # The visible yield above only reaches the user's screen.
                # Without also placing the notice in the conversation the
                # model never sees it and cannot react to it.
                _notice = f"[System: {model_message.strip()}]"
                _last = conversation[-1] if conversation else None
                if _last is not None and _last.get("role") == "user":
                    _prev = _last.get("content")
                    if isinstance(_prev, list):
                        # user[tool_result] turn from the previous iteration:
                        # append inside it rather than creating a second
                        # consecutive user turn, which some models answer with
                        # an empty completion.
                        _prev.append({"type": "text", "text": _notice})
                    elif isinstance(_prev, str):
                        _last["content"] = _prev + "\n\n" + _notice
                    else:
                        _last["content"] = str(_prev) + "\n\n" + _notice
                else:
                    conversation.append({"role": "user", "content": _notice})
                await asyncio.sleep(0.1)  # Ensure message is sent
            
            # Check for user feedback at the start of each iteration
            if _fb_key and iteration > 0:  # Skip check on first iteration
                # Yield to event loop so the feedback monitor task can deposit
                # any items it picked up from the asyncio Queue.
                await asyncio.sleep(0)
                for fb in _drain_pending_feedback():
                    if fb['type'] == 'interrupt':
                        yield track_yield({'type': 'text', 'content': '\n\n**User requested stop.**\n\n'})
                        yield track_yield({'type': 'stream_end'})
                        if _feedback_monitor_task:
                            _feedback_monitor_task.cancel()
                        return
                    feedback_message = fb.get('message', '')
                    if is_stop_directive(feedback_message):
                        yield track_yield({'type': 'text', 'content': f"\n\n**User feedback:** {feedback_message}\n**Stopping execution as requested.**\n\n"})
                        yield track_yield({'type': 'stream_end'})
                        if _feedback_monitor_task:
                            _feedback_monitor_task.cancel()
                        return
                    logger.info(f"🔄 FEEDBACK_INTEGRATION: Iteration-level directive: {feedback_message}")
                    conversation.append({
                        "role": "user",
                        "content": f"[User feedback]: {feedback_message}"
                    })
                    yield track_yield({
                        'type': 'text',
                        'content': f"\n\n**📝 Feedback received:** {feedback_message}\n**Adjusting approach...**\n\n"
                    })
                    # Send SSE ack so frontend can update status
                    yield track_yield({
                        'type': 'feedback_delivered',
                        'message': feedback_message[:80],
                        'feedback_ids': delivered_feedback_ids(fb),
                    })
            
            # Log last 2 messages to debug conversation state
            if len(conversation) >= 2:
                for i, msg in enumerate(conversation[-2:]):
                    role = msg.get('role', msg.get('type', 'unknown'))
                    content = msg.get('content', '')
                    content_preview = str(content)[:150] if content else 'empty'
                    logger.debug(f"🔍 CONV_DEBUG: Message -{2-i}: role={role}, content_preview={content_preview}")
            
            tools_executed_this_iteration = False  # Track if tools were executed in this iteration
            blocked_tools_this_iteration = 0  # Track blocked tools to prevent runaway loops
            commands_this_iteration = []  # Track commands executed in this specific iteration
            last_stop_reason = None  # Track whether model was cut off (max_tokens) or finished (end_turn)
            # Refusal detail for the recovery gate (app/utils/refusal_details.py).
            last_stop_category = None
            last_stop_explanation = None
            _first_content_at = None  # When this iteration's first content event arrived
            non_retryable_error_surfaced = False  # Provider yielded a fatal ErrorEvent (e.g. CONTEXT_LIMIT)
            thinking_signature_retry_pending = False  # Signature 400: thinking stripped, re-send
            interrupted_resume_attempted = False  # At most one mid-stream resume per iteration
            interrupted_stream_resumed = False  # A mid-stream fault was resumed and produced content
            empty_tool_calls_this_iteration = 0  # Track empty tool calls in this iteration
            thinking_text = ""  # Track thinking/reasoning content (DeepSeek R1)
            reasoning_content_text = ""  # Flat OpenAI-compatible reasoning for history replay (ds4/DeepSeek, GLM)
            thinking_tag_opened = False  # Whether we've emitted the opening <thinking-data> tag
            # Completed signed thinking blocks from THIS iteration, echoed back
            # in the assistant turn so the model's reasoning survives the tool
            # round-trip instead of being re-derived from scratch each time.
            # Per-iteration by design: only the turn whose tool_use the pending
            # tool_result answers needs them, and nothing is persisted.
            completed_thinking_blocks: List[Dict[str, Any]] = []
            # Tool-search blocks the API requires back verbatim (PassbackBlock);
            # echoed with the thinking blocks, never gated by the thinking switch.
            passback_blocks: List[Dict[str, Any]] = []
            # Content-block index of the FIRST text block in this response —
            # ordering metadata for thinking passback.  The echoed assistant
            # turn must keep blocks in original order (interleaved thinking
            # sits BETWEEN tool_use blocks and may not be moved).
            first_text_block_index = None
            deferred_feedback_messages: List[str] = []  # Feedback caught during tool exec, injected after conversation is built
            deferred_feedback_items: List[dict] = []  # The same feedback as drained items; acked when injected
            continuation_happened = False  # Track if code block continuation occurred

            # Streaming repetition detection state (reset per iteration)
            from app.utils.repetition_guard import (
                SentenceRepetitionGuard, StoppableStream)
            self._repetition_guard = SentenceRepetitionGuard()
            self._repetition_suppressed = False
            
            # Safety guard: prevent sending conversation ending with assistant message
            # to models that don't support assistant prefill (e.g. Opus 4 via Bedrock)
            if (iteration > 0 and conversation and
                    conversation[-1].get('role') == 'assistant' and
                    not self.model_config.get('supports_assistant_prefill', True)):
                logger.info(
                    f"🛑 PREFILL_GUARD: Iteration {iteration} would send conversation ending "
                    f"with assistant message to non-prefill model. Ending stream."
                )
                yield {'type': 'stream_end'}
                break

            # Build provider-agnostic config for this iteration
            provider_config = self._build_provider_config(iteration, consecutive_empty_tool_calls)

            # Periodic tool-use reinforcement for long conversations.
            # After many iterations the model can drift into narrating tool
            # calls instead of invoking them.  A brief reminder every 15
            # iterations keeps it on track without cluttering short sessions.
            if iteration > 0 and iteration % 15 == 0 and tools:
                # Only inject if the conversation doesn't already end with
                # a reinforcement message (avoid stacking them)
                last_content = conversation[-1].get('content', '') if conversation else ''
                if isinstance(last_content, str) and 'always use the provided tool calling API' not in last_content:
                    conversation.append(self._build_tool_reminder_message())
                    logger.info(
                        f"🔄 REINFORCEMENT: Injected periodic tool-use reminder "
                        f"at iteration {iteration}"
                    )

            # Apply throttle-driven token reduction if active
            if throttle_state.get('max_output_tokens_override'):
                provider_config.max_output_tokens = throttle_state['max_output_tokens_override']
                self._max_tokens_source = 'throttle'

            # Which setting chose this request's output limit: logged on the
            # first iteration and again whenever source or value changes.
            _mt_key = (getattr(self, '_max_tokens_source', 'unknown'),
                       provider_config.max_output_tokens)
            if iteration == 0 or _mt_key != getattr(self, '_last_max_tokens_log', None):
                self._last_max_tokens_log = _mt_key
                logger.info(
                    "🎚️ MAX_TOKENS_SOURCE iteration=%s source=%s value=%s "
                    "model_config_max=%s env=%s throttle_override=%s",
                    iteration, _mt_key[0], _mt_key[1],
                    (self.model_config or {}).get('max_output_tokens'),
                    os.environ.get('ZIYA_MAX_OUTPUT_TOKENS'),
                    throttle_state.get('max_output_tokens_override'),
                )

            logger.debug(f"🔍 REQUEST_DEBUG: Iteration {iteration}, provider={self.provider.provider_name}")
            logger.debug(f"   Messages: {len(conversation)}, max_tokens: {provider_config.max_output_tokens}")
            total_chars = self._count_conversation_chars(conversation)
            logger.debug(f"   Total conversation size: {total_chars:,} chars across {len(conversation)} messages")

            try:
                iteration_start_time = time.time()
                
                # Initialize tool_results early so it's available in exception handlers
                tool_results = []
                tool_use_blocks = []
                
                # Track usage for this specific iteration
                iteration_usage = IterationUsage()

                # Usage ledger: write the estimate row now so a call that
                # never returns usage (throttle, abort) still leaves an
                # italic trace.  Replaced with provider-reported counts
                # where iteration_usages is appended below.  chars/4 is a
                # deliberately cheap pre-flight figure; its status flag
                # says it is an estimate.
                from app.cost.meter import open_iteration as _usage_open
                # getattr: the executor is also built via __new__ in the
                # stream-loop harnesses and by callers that set model_id
                # directly, so endpoint/region may be absent.  The meter
                # already coerces a missing provider to "unknown".
                _usage_record_id = _usage_open(
                    provider=getattr(self, 'endpoint', None),
                    model_id=getattr(self, 'model_id', None),
                    region=getattr(self, 'region', None),
                    conversation_id=conversation_id, project_root=project_root,
                    iteration=iteration, estimated_input_tokens=total_chars // 4,
                    is_delegate=is_delegate)
                
                # Process this iteration's stream - collect ALL tool calls first
                assistant_text = ""
                yielded_text_length = 0  # Track how much text we've yielded
                all_tool_calls = []  # Collect all tool calls from this response
                
                active_tools = {}
                expected_tools = set()
                completed_tools = set()
                skipped_tools = set()  # Track tools we're skipping due to limits
                executed_tool_signatures = set()  # Track tool name + args to prevent duplicates
                _feedback_received = False  # When True, skip remaining tools so model sees feedback immediately
                # Tool calls whose execution is deferred to a single batch
                # dispatched after this iteration's content blocks close, so
                # consecutive read-only calls overlap (see app/tool_batch.py).
                pending_tool_ctxs = []
                # The leading reads start as each tool_use block closes
                # (app/utils/tool_prestart.py).  A retried iteration lands here
                # again, so the previous attempt's calls are reaped first.
                from app.utils.tool_prestart import ToolPrestarter
                if _prestart is not None:
                    await _prestart.discard()
                _prestart = ToolPrestarter()
                
                # Initialize content buffer and visualization detector
                content_buffer = ""
                viz_buffer = ""  # Track potential visualization blocks
                in_viz_block = False
                
                # Code block continuation tracking
                code_block_tracker = {
                    'in_block': False,
                    'block_type': None,
                    # Monotonic count of fence transitions (open / close /
                    # implicit close+reopen). Used as a one-directional reset
                    # signal for the non-prefill block-continuation stall cap.
                    'fence_transitions': 0,
                    'fence_indent': 0,
                    'accumulated_content': ''
                }
                
                # Text delta processing state — shared across all text_delta
                # events within this iteration.
                from app.text_delta_processor import TextDeltaState
                _td_state = TextDeltaState(
                    code_block_tracker=code_block_tracker,
                    iteration_start_time=iteration_start_time,
                    conversation_id=conversation_id,
                )

                # Track event count for debugging
                event_count = 0
                
                # Periodic feedback check state — check every 50 events
                # or every 2 seconds during text streaming
                _last_feedback_check_time = time.time()

                # Stream via provider — yields normalized StreamEvent objects
                from app.providers.base import (
                    TextDelta, ToolUseStart, ToolUseInput, ToolUseEnd,
                    UsageEvent, ThinkingDelta, ThinkingBlock, ErrorEvent,
                    ErrorType, StreamEnd, ProcessingEvent, PassbackBlock)
                # Stoppable so the repetition guard can close the upstream
                # stream (ending generation and its cost); the wrapper then
                # yields StreamEnd(stop_reason='repetition'), so the normal
                # message_stop handling below still runs.
                # Signed thinking is bound to the tools array as well as the
                # prefix ("The tools list differs from the one this block was
                # created with"): a load_server_tools rebuild or a retool
                # between requests invalidates every block echoed so far.
                from app.utils.thinking_signature import tools_fingerprint
                _tools_fp = tools_fingerprint(bedrock_tools)
                if _thinking_tools_fp is not None and _tools_fp != _thinking_tools_fp:
                    _n_tl = self._strip_thinking_blocks(conversation)
                    if _n_tl:
                        logger.info(
                            "🧠 THINKING_TOOLS_CHANGED: tools array changed since the "
                            "last request; removed %d echoed thinking block(s) "
                            "(iteration=%s).", _n_tl, iteration)
                _thinking_tools_fp = _tools_fp
                # A continuation re-sends these, so the blocks stay valid.
                self._turn_request_tools = bedrock_tools
                self._turn_request_thinking = getattr(provider_config, 'thinking', None)
                _provider_stream = StoppableStream(self.provider.stream_response(
                    conversation, system_content, bedrock_tools, provider_config
                ))
                async for stream_event in _provider_stream:
                    event_count += 1

                    # --- Periodic feedback check during streaming ---
                    # Without this, an interrupt sent while the model is
                    # streaming text wouldn't take effect until
                    # message_stop, which can be minutes later.
                    _now = time.time()
                    if (event_count % 50 == 0 or _now - _last_feedback_check_time > 2.0):
                        _last_feedback_check_time = _now
                        await asyncio.sleep(0)  # let monitor deposit
                        # PEEK — do not drain.  Non-stop feedback must stay
                        # in _pending_feedback for the iteration-boundary
                        # drain points to inject with proper conversation
                        # framing.  The old drain-and-re-append cycled every
                        # pending item through the list every 2 seconds,
                        # scrambling arrival order against newly arriving
                        # items and racing the other drain points.
                        if any(fb.get('type') == 'interrupt' for fb in _pending_feedback):
                            yield track_yield({'type': 'text', 'content': '\n\n**User requested stop.**\n\n'})
                            yield track_yield({'type': 'stream_end'})
                            if _feedback_monitor_task:
                                _feedback_monitor_task.cancel()
                            await _prestart.discard()
                            return
                        _stop_fb = next(
                            (fb for fb in _pending_feedback
                             if fb.get('type') == 'feedback' and is_stop_directive(fb.get('message', ''))),
                            None)
                        if _stop_fb is not None:
                            _fb_msg = _stop_fb.get('message', '')
                            yield track_yield({'type': 'text', 'content': f"\n\n**User feedback:** {_fb_msg}\n**Stopping as requested.**\n\n"})
                            yield track_yield({'type': 'stream_end'})
                            if _feedback_monitor_task:
                                _feedback_monitor_task.cancel()
                            await _prestart.discard()
                            return
                        if _pending_feedback:
                            logger.debug(f"🔄 MID_STREAM_FEEDBACK: {len(_pending_feedback)} message(s) pending, will inject at next drain point")

                    # --- Usage tracking ---
                    if isinstance(stream_event, UsageEvent):
                        self._handle_usage_event(
                            stream_event, iteration_usage, iteration,
                            conversation_id, conversation, system_content,
                            throttle_state,
                        )
                        continue  # UsageEvent fully handled, next stream_event

                    # --- Convert StreamEvent to legacy chunk dict ---
                    # Processing heartbeat — forward to frontend so it can
                    # show a 'thinking' spinner instead of a stall error.
                    if isinstance(stream_event, ProcessingEvent):
                        yield track_yield({
                            'type': 'processing',
                            'phase': stream_event.phase,
                            'elapsed_seconds': stream_event.elapsed_seconds,
                            'timestamp': f"{int((time.time() - iteration_start_time) * 1000)}ms"
                        })
                        continue

                    # First event that is neither usage nor a heartbeat: the
                    # response has begun.  A refusal reports how long it had
                    # been streaming, not how long the first byte took.
                    if _first_content_at is None:
                        _first_content_at = time.time()

                    # Bridge: translate provider events into the chunk format
                    # the existing orchestration code expects.  This avoids
                    # rewriting 800 lines of battle-tested orchestration logic
                    # in a single pass.  A future cleanup pass can replace
                    # the chunk['type'] dispatch with isinstance() dispatch.
                    if isinstance(stream_event, TextDelta):
                        from app.mcp.response_validator import sanitize_text as _sanitize
                        _clean = _sanitize(stream_event.content) if stream_event.content else ''
                        if first_text_block_index is None and stream_event.content:
                            # Where the merged text belongs when the assistant
                            # turn is rebuilt in original block order.
                            first_text_block_index = stream_event.index
                        chunk = {'type': 'content_block_delta',
                                 # Block index for per-segment text tracking
                                 # (thinking passback with multi-text turns).
                                 'index': stream_event.index,
                                 'delta': {'type': 'text_delta', 'text': _clean}}
                    elif isinstance(stream_event, ToolUseStart):
                        chunk = {'type': 'content_block_start',
                                 'index': stream_event.index,
                                 'content_block': {'type': 'tool_use',
                                                   'id': stream_event.id,
                                                   'name': stream_event.name}}
                    elif isinstance(stream_event, ToolUseInput):
                        chunk = {'type': 'content_block_delta',
                                 'index': stream_event.index,
                                 'delta': {'type': 'input_json_delta',
                                           'partial_json': stream_event.partial_json}}
                    elif isinstance(stream_event, ToolUseEnd):
                        chunk = {'type': 'content_block_stop',
                                 'index': stream_event.index}
                    elif isinstance(stream_event, ThinkingDelta):
                        # "quiet": backends with a server-side display knob
                        # already send nothing; the OpenAI-compatible providers
                        # stream raw chain of thought with no such knob, so
                        # this drop is the only way to honour the tier there.
                        # Billing is unaffected; passback (ThinkingBlock) is
                        # untouched.
                        from app.utils.thinking_options import suppress_thinking_deltas
                        if (provider_config.thinking is not None
                                and suppress_thinking_deltas(provider_config.thinking.display)):
                            continue
                        chunk = {'type': 'content_block_delta',
                                 'delta': {'type': 'thinking_delta',
                                           'thinking': stream_event.content}}
                    elif isinstance(stream_event, PassbackBlock):
                        passback_blocks.append({**stream_event.block, '_index': stream_event.index})
                        continue
                    elif isinstance(stream_event, ThinkingBlock):
                        if stream_event.block_type == 'reasoning_content':
                            # Flat OpenAI-compatible reasoning (ds4/DeepSeek,
                            # z.ai GLM) — NOT a signed Anthropic block. Kept in
                            # its own accumulator and echoed as a top-level
                            # reasoning_content string on the assistant turn,
                            # never mixed into the content-block array below.
                            reasoning_content_text += stream_event.content or ''
                            continue
                        # Completed reasoning block — collected for passback,
                        # never turned into a display chunk (ThinkingDelta
                        # already streamed the visible text).  Kept in arrival
                        # order so the echoed turn matches the block order the
                        # model actually produced.
                        # '_index' records the block's position in the original
                        # response so the echoed turn can interleave thinking
                        # with tool_use exactly as the model emitted it; the
                        # provider strips it before the block goes to the API.
                        completed_thinking_blocks.append(
                            {'type': 'redacted_thinking',
                             'data': stream_event.data or '',
                             '_index': stream_event.index}
                            if stream_event.block_type == 'redacted_thinking'
                            else {'type': 'thinking',
                                  'thinking': stream_event.content,
                                  'signature': stream_event.signature,
                                  '_index': stream_event.index}
                        )
                        continue
                    elif isinstance(stream_event, ErrorEvent):
                        if stream_event.retryable:
                            # Raise so the outer except handler applies
                            # intelligent throttle backoff and retry logic
                            raise ProviderStreamError(stream_event)
                        elif (stream_event.resumable
                              and assistant_text.strip()
                              and not interrupted_resume_attempted):
                            # A transient fault cut the stream short AFTER
                            # partial text was emitted.  The provider cannot
                            # retry — a from-scratch retry would append a
                            # second full response to the text the consumer
                            # already accumulated — but WE own that text, so
                            # rewind to the last complete line and resume via
                            # the same prefill machinery the unclosed-fence
                            # continuation path uses.
                            interrupted_resume_attempted = True
                            logger.warning(
                                f"🩹 RESUME_INTERRUPTED: "
                                f"{stream_event.error_type.name} mid-stream after "
                                f"{len(assistant_text)} chars — resuming from the "
                                f"last complete line instead of ending the turn"
                            )
                            # Send what the display buffers still hold, so
                            # the consumer has all of assistant_text before
                            # it is told what to drop.  Unsent, that text
                            # never reached the consumer at all.
                            if hasattr(self, '_content_optimizer'):
                                _r_held = self._content_optimizer.flush_remaining()
                                if _r_held:
                                    self._update_code_block_tracker(_r_held, code_block_tracker)
                                    yield track_yield({
                                        'type': 'text',
                                        'content': _r_held,
                                        'timestamp': f"{int((time.time() - iteration_start_time) * 1000)}ms",
                                    })
                            _r_before = assistant_text
                            _r_lines = assistant_text.split('\n')
                            if _r_lines and _r_lines[-1].strip():
                                _r_lines = _r_lines[:-1]
                            assistant_text = '\n'.join(_r_lines)
                            yield track_yield({
                                'type': 'continuation_rewind',
                                'rewind_line': len(_r_lines),
                                # See app/utils/continuation_rewind.py.
                                'drop_tail': _r_before[len(assistant_text):],
                                'timestamp': f"{int((time.time() - iteration_start_time) * 1000)}ms",
                            })
                            _resume_had_content = False
                            async for _r_chunk in self._continue_incomplete_code_block(
                                conversation, code_block_tracker, system_content,
                                mcp_manager, iteration_start_time, assistant_text,
                                resume_prompt=(
                                    "Your previous response was cut off mid-stream "
                                    "by a transient network or server fault — not "
                                    "because you had finished. Continue from exactly"
                                    " where the text above stops. Do not repeat, "
                                    "restate, or summarize what is already there, "
                                    "and do not start over; if it stopped "
                                    "mid-sentence or mid-structure, pick up at that"
                                    " exact point."
                                ),
                                strip_leading_fence=False,
                            ):
                                if _r_chunk.get('content'):
                                    _resume_had_content = True
                                    self._update_code_block_tracker(
                                        _r_chunk['content'], code_block_tracker)
                                    assistant_text += _r_chunk['content']
                                yield _r_chunk
                            if _resume_had_content:
                                interrupted_stream_resumed = True
                            else:
                                # The resume bought nothing — surface the
                                # original fault instead of silently
                                # truncating the turn.
                                logger.warning(
                                    "🩹 RESUME_INTERRUPTED: resume produced no "
                                    "content — surfacing original error"
                                )
                                non_retryable_error_surfaced = True
                                yield build_provider_error_chunk(
                                    stream_event.message,
                                    error_type=stream_event.error_type)
                            break
                        else:
                            # A signed thinking block whose prefix was
                            # rewritten after it was produced fails the whole
                            # request.  Without the echoed thinking the same
                            # request is valid, so strip it and re-send once
                            # instead of ending the turn.
                            from app.utils.thinking_signature import is_thinking_signature_error
                            if (thinking_signature_retries < 3
                                    and not assistant_text
                                    and is_thinking_signature_error(stream_event.message)):
                                thinking_signature_retries += 1
                                _n_sig = self._strip_thinking_blocks(conversation)
                                if _n_sig:
                                    thinking_signature_retry_pending = True
                                    logger.warning(
                                        "🧠 THINKING_SIGNATURE_RETRY: request rejected "
                                        "(%s); removed %d echoed thinking block(s), "
                                        "retrying once (iteration=%s).",
                                        stream_event.message[:200], _n_sig, iteration,
                                    )
                                    break
                            if stream_event.error_type == ErrorType.CONTEXT_LIMIT:
                                self._record_overflow_pressure(conversation_id, stream_event.message)
                                # Make room in place first: fold older tool
                                # output, then (a person's turn) drop the
                                # results this request added; send once more.
                                from app.utils import overflow_resend
                                _recovered = await overflow_resend.recover_async(
                                    conversation_id, conversation, iteration,
                                    stream_event.message, system_content=system_content,
                                    background=self._background_turn,
                                    all_tools=all_tools, tools=bedrock_tools,
                                    project_root=project_root,
                                    allow_tool_move=not tool_allowlist)
                                if _recovered:
                                    if _recovered.get('retool'):
                                        # Unused tools were moved within reach.
                                        (all_tools, bedrock_tools, builtin_tool_names,
                                         internal_tool_names, optional_only_tools) = await self._load_and_prepare_tools(
                                            extra_tools, tool_allowlist=tool_allowlist,
                                            messages=messages, project_root=project_root,
                                            conversation_id=conversation_id,
                                            tool_denylist=tool_denylist,
                                            unattended=unattended,
                                        )
                                    yield track_yield({'type': 'text', 'content': _recovered['line']})
                                    thinking_signature_retry_pending = True
                                    break
                                # An unattended turn decides for itself: the
                                # planner's plan is applied (files to handles,
                                # mute, shed, drop files) and the request sent
                                # again; or a trimmed file set is left for the
                                # handoff below; or, when nothing fits, the
                                # parent is told and the turn ends.
                                from app.utils import overflow_unattended
                                _un = await overflow_unattended.recover(
                                    conversation_id, conversation, iteration,
                                    stream_event.message, system_content=system_content,
                                    project_root=project_root,
                                    all_tools=all_tools, tools=bedrock_tools,
                                    background=self._background_turn)
                                if _un and _un['action'] == 'resume':
                                    system_content = _un['system_content']
                                    if _un.get('retool'):
                                        (all_tools, bedrock_tools, builtin_tool_names,
                                         internal_tool_names, optional_only_tools) = await self._load_and_prepare_tools(
                                            extra_tools, tool_allowlist=tool_allowlist,
                                            messages=messages, project_root=project_root,
                                            conversation_id=conversation_id,
                                            tool_denylist=tool_denylist,
                                            unattended=unattended,
                                        )
                                    yield track_yield({'type': 'text', 'content': _un['line']})
                                    thinking_signature_retry_pending = True
                                    break
                                # An unattended turn the provider refuses cannot go
                                # on.  The tool results this request added are
                                # removed and the model is asked for its handoff
                                # draft; the smaller request is sent once more.
                                from app.utils import auto_handoff
                                if (not (_un and _un['action'] == 'stop')
                                        and await auto_handoff.on_rejection(
                                        conversation_id, conversation, iteration,
                                        stream_event.message,
                                        background=self._background_turn)):
                                    thinking_signature_retry_pending = True
                                    break
                            # Non-retryable (e.g. CONTEXT_LIMIT) — surface to user
                            non_retryable_error_surfaced = True
                            from app.utils.infra_errors import authorization_denial
                            _authz = authorization_denial(stream_event.message or "")
                            if _authz:
                                from app.plugins import get_active_auth_provider as _authz_provider
                                yield self._authz_error_info(
                                    _authz, stream_event.message,
                                    _authz_provider())['error_chunk']
                            elif stream_event.error_type == ErrorType.AUTH:
                                # A person's turn that has done work waits
                                # for the credential and repeats this call.
                                _auth_resumed = False
                                if self._auth_wait_applies(
                                        conversation_id, iteration, unattended=unattended,
                                        is_delegate=is_delegate, throttle_state=throttle_state):
                                    async for _aev in self._hold_for_credentials(
                                            iteration, throttle_state,
                                            lambda: bool(_pending_feedback) or (
                                                cancel_event is not None and cancel_event.is_set())):
                                        if _aev.get('type') == self._AUTH_WAIT_DECISION:
                                            _auth_resumed = _aev['resume']
                                        else:
                                            yield _aev
                                if _auth_resumed:
                                    # The re-send path the signature retry uses.
                                    non_retryable_error_surfaced = False
                                    thinking_signature_retry_pending = True
                                    break
                                # Route through the same credential-help
                                # template every other auth-error surface
                                # uses, instead of showing raw provider text.
                                from app.plugins import get_active_auth_provider
                                _auth_provider = get_active_auth_provider()
                                _help = (_auth_provider.get_credential_help_message()
                                          if _auth_provider else stream_event.message)
                                yield {
                                    'type': 'error', 'error': 'authentication_error',
                                    'error_type': 'authentication_error',
                                    'content': _help, 'detail': stream_event.message,
                                    'can_retry': True, 'retry_message': _help,
                                }
                            else:
                                _install_msg = missing_install_message(stream_event.message)
                                if _install_msg:
                                    # Install removed under the running server
                                    # (upgrade pruned the old venv): say so.
                                    yield {
                                        'type': 'error', 'error_type': 'installation_changed',
                                        'content': _install_msg, 'detail': stream_event.message,
                                        'can_retry': False,
                                    }
                                else:
                                    # Tags recognisable provider messages (e.g. a
                                    # local server's memory ceiling) so the
                                    # frontend can show a specific banner instead
                                    # of the generic collapsed error block.
                                    # A refused prompt that could not be
                                    # recovered: the error carries the recovery
                                    # record, which the client shows as a card.
                                    _ov_chunk = None
                                    if (stream_event.error_type == ErrorType.CONTEXT_LIMIT
                                            and not self._background_turn):
                                        from app.utils import overflow_collect
                                        _ov_chunk = overflow_collect.error_chunk(
                                            conversation_id, conversation, system_content,
                                            iteration, stream_event.message,
                                            project_root=project_root,
                                            all_tools=all_tools, tools=bedrock_tools)
                                    elif stream_event.error_type == ErrorType.CONTEXT_LIMIT:
                                        # A background turn (the handoff draft) is not
                                        # recovered or held; the client falls back to a
                                        # drafter conversation.  Tagged so it classifies
                                        # on error_type, not on the provider's text.
                                        from app.utils.provider_error_chunks import build_context_limit_chunk
                                        _ov_chunk = build_context_limit_chunk(stream_event.message)
                                    # Mid-turn, on a turn a person sent: keep
                                    # the turn open while they choose on the
                                    # card, then apply the choice and re-send.
                                    _ov_resume = _ov_quiet = _ov_retool = False
                                    if (_ov_chunk and iteration > 0 and not unattended
                                            and not is_delegate and not self._background_turn):
                                        from app.utils import overflow_hold
                                        async for _hev in overflow_hold.hold_turn(
                                                conversation_id, conversation, system_content, _ov_chunk,
                                                cancel_requested=lambda: bool(_pending_feedback) or (
                                                    cancel_event is not None and cancel_event.is_set()),
                                                project_root=project_root,
                                                all_tools=all_tools, tools=bedrock_tools):
                                            if _hev.get('type') == overflow_hold.DECISION:
                                                _ov_resume = _hev['resume']
                                                _ov_quiet = _hev['quiet']
                                                if _ov_resume:
                                                    system_content = _hev['system_content']
                                                    _ov_retool = bool(_hev.get('retool'))
                                                    yield track_yield({'type': 'text', 'content': _hev['line']})
                                            else:
                                                yield _hev
                                    if _ov_resume:
                                        non_retryable_error_surfaced = False
                                        thinking_signature_retry_pending = True
                                        if _ov_retool:
                                            # The resume moved unused tools within reach.
                                            (all_tools, bedrock_tools, builtin_tool_names,
                                             internal_tool_names, optional_only_tools) = await self._load_and_prepare_tools(
                                                extra_tools, tool_allowlist=tool_allowlist,
                                                messages=messages, project_root=project_root,
                                                conversation_id=conversation_id,
                                                tool_denylist=tool_denylist,
                                                unattended=unattended,
                                            )
                                    elif not _ov_quiet:
                                        yield _ov_chunk or build_provider_error_chunk(
                                            stream_event.message,
                                            error_type=stream_event.error_type)
                            break
                    elif isinstance(stream_event, StreamEnd):
                        # A completed call ends this fault episode. Unrelated
                        # failures later in the turn get a fresh retry budget;
                        # consecutive failures still exhaust the same limit.
                        throttle_state['retry_count'] = 0
                        throttle_state['auth_waits'] = 0
                        chunk = {'type': 'message_stop',
                                 'stop_reason': stream_event.stop_reason,
                                 'stop_category': stream_event.stop_category,
                                 'stop_explanation': stream_event.stop_explanation}
                    else:
                        logger.info(
                            f"🔍 UNHANDLED_EVENT: {type(stream_event).__name__} "
                            f"— {str(stream_event)[:150]}"
                        )
                        continue
                    
                    if chunk['type'] == 'content_block_start':
                        # We already decoded the chunk above for metrics, reuse it
                        content_block = chunk.get('content_block', {})
                        logger.debug(f"🔍 CHUNK_DEBUG: content_block_start - type: {content_block.get('type')}, id: {content_block.get('id')}")
                        if content_block.get('type') == 'tool_use':
                            # FLUSH any buffered content before tool starts.  Feed
                            # the tracker first, as every other optimizer drain
                            # does, so it never holds a stale partial line.
                            if hasattr(self, '_content_optimizer'):
                                remaining = self._content_optimizer.flush_remaining()
                                if remaining:
                                    self._update_code_block_tracker(remaining, code_block_tracker)
                                    yield track_yield({
                                        'type': 'text',
                                        'content': remaining,
                                        'timestamp': f"{int((time.time() - iteration_start_time) * 1000)}ms"
                                    })
                            # Flush block-opening buffer too — text ending
                            # with backticks can get stuck here indefinitely
                            if hasattr(self, '_block_opening_buffer') and self._block_opening_buffer:
                                assistant_text += self._block_opening_buffer
                                self._update_code_block_tracker(self._block_opening_buffer, code_block_tracker)
                                yield track_yield({
                                    'type': 'text',
                                    'content': self._block_opening_buffer,
                                    'timestamp': f"{int((time.time() - iteration_start_time) * 1000)}ms"
                                })
                                self._block_opening_buffer = ""
                            if content_buffer.strip():
                                yield track_yield({
                                    'type': 'text',
                                    'content': content_buffer,
                                    'timestamp': f"{int((time.time() - iteration_start_time) * 1000)}ms"
                                })
                                content_buffer = ""
                            
                            tool_id = content_block.get('id')
                            tool_name = content_block.get('name')
                            if tool_id and tool_name:
                                # Check for duplicates FIRST
                                tool_signature = f"{tool_name}_{tool_id}"
                                if tool_signature in executed_tool_signatures:
                                    logger.debug(f"🔍 DUPLICATE_SKIP: Tool {tool_signature} already executed")
                                    skipped_tools.add(chunk.get('index'))
                                    continue
                                
                                # Send tool_start event to frontend only (not to model)
                                # This prevents contamination of model training data
                                
                                # Mark as executed to prevent duplicates
                                executed_tool_signatures.add(tool_signature)
                                
                                # Collect tool call instead of executing immediately
                                all_tool_calls.append({
                                    'id': tool_id,
                                    'name': tool_name,
                                    'args': {},
                                    # Original content-block index — ordering
                                    # metadata for thinking passback.
                                    'index': chunk.get('index'),
                                })
                                logger.debug(f"🔍 COLLECTED_TOOL: {tool_name} (id: {tool_id})")
                                
                                active_tools[tool_id] = {
                                    'name': tool_name,
                                    'partial_json': '',
                                    'index': chunk.get('index')
                                }

                    elif chunk['type'] == 'content_block_delta':
                        delta = chunk.get('delta', {})
                        tool_id = chunk.get('index')  # Get tool ID from chunk index
                        
                        # Skip processing if this tool is in our skipped set
                        if tool_id in skipped_tools:
                            continue
                            
                        if delta.get('type') == 'text_delta':
                            # Process text delta via extracted helper
                            from app.text_delta_processor import process_text_delta

                            # Streaming repetition suppression: if we already
                            # detected a degenerate loop, drop further text.
                            # It is NOT appended to assistant_text: that is the
                            # model's own record of this turn, and it must match
                            # what the user was shown. Appending it made the
                            # model believe its answer was complete while the
                            # user's copy was truncated, so a later "you were
                            # cut off" continuation contradicted what it saw.
                            if self._repetition_suppressed:
                                continue

                            # Close the open thinking block when the model
                            # transitions to answer text.  Explicit rather than
                            # inferred by the frontend: a block must collapse
                            # the moment ITS reasoning is done, not when the
                            # whole turn ends.
                            if thinking_tag_opened:
                                thinking_tag_opened = False
                                yield track_yield({
                                    'type': 'thinking',
                                    'done': True,
                                    'timestamp': f"{int((time.time() - iteration_start_time) * 1000)}ms",
                                })
                            text = delta.get('text', '')
                            _td_state.assistant_text = assistant_text
                            # Which content block this text belongs to —
                            # recorded so per-block text segments can be
                            # rebuilt for thinking passback (multi-text
                            # adaptive-thinking turns).
                            if chunk.get('index') is not None:
                                _td_state.current_block_index = chunk.get('index')
                            _td_events = process_text_delta(self, text, _td_state)
                            for _td_evt in _td_events:
                                # Fake tool-call dispatch: the text-delta
                                # processor detected a complete fake fence
                                # block.  Execute it via the real tool
                                # mechanism instead of letting the synthetic
                                # display leak to the frontend.
                                if _td_evt.get('type') == 'fake_tool_detected':
                                    _ft_name = _td_evt.get('tool_name')
                                    _ft_cmd = _td_evt.get('command', '')
                                    # Generate the fake_id ourselves so the
                                    # display, result, and all_tool_calls
                                    # entry all reference the same ID.
                                    _ft_id = f'fake_{len(tool_results)}'
                                    logger.info(
                                        "🔧 FAKE_TOOL_DISPATCH: tool=%r "
                                        "normalized=%r cmd_len=%d id=%s",
                                        _ft_name,
                                        _td_evt.get('normalized_tool_name'),
                                        len(_ft_cmd), _ft_id,
                                    )
                                    try:
                                        _ft_display, _ft_result = await self._execute_fake_tool(
                                            _ft_name, _ft_cmd, assistant_text,
                                            tool_results, mcp_manager, tool_id=_ft_id,
                                        )
                                    except Exception as _ft_err:  # noqa: BLE001
                                        logger.error(
                                            "🔧 FAKE_TOOL_EXEC_ERROR: %s",
                                            _ft_err, exc_info=True,
                                        )
                                        _ft_display = None
                                        _ft_result = None
                                    if _ft_display:
                                        # Atomically append to BOTH lists.
                                        # An off-by-one mismatch (tool_results
                                        # has an entry but all_tool_calls
                                        # doesn't) silently corrupts the
                                        # assistant message — the orphan
                                        # filter strips the matched call from
                                        # all_tool_calls, the unmatched result
                                        # has no corresponding tool_use block,
                                        # and Bedrock receives a malformed
                                        # message that can hang the request.
                                        tool_results.append({
                                            'tool_id': _ft_id,
                                            'tool_name': _ft_name,
                                            'result': _ft_result,
                                        })
                                        all_tool_calls.append({
                                            'id': _ft_id,
                                            'name': _ft_name,
                                            'args': {'command': _ft_cmd},
                                        })
                                        tools_executed_this_iteration = True
                                        # Emit synthetic tool_start so the
                                        # frontend gets a unique marker per
                                        # fake call — without this, multiple
                                        # fake_displays overwrite each other
                                        # in the rendered output (the
                                        # "rewinding" symptom).
                                        yield track_yield({
                                            'type': 'tool_start',
                                            'tool_id': _ft_id,
                                            'tool_name': _ft_name,
                                            'tool_input': {'command': _ft_cmd},
                                        })
                                        yield track_yield(_ft_display)
                                    continue
                                yield track_yield(_td_evt)
                            # Sync mutable state back to local vars
                            assistant_text = _td_state.assistant_text
                            viz_buffer = _td_state.viz_buffer
                            in_viz_block = _td_state.in_viz_block
                            if _td_state.hallucination_detected:
                                hallucination_this_iteration = True
                                parrot_match_this_iteration = _td_state.parrot_match
                                break

                            # Check for autoregressive degeneration in real time.
                            # The guard is fed the RAW delta and tracks fences
                            # itself; text inside any fenced block is ignored.
                            #
                            # Gating on code_block_tracker was unreliable: the
                            # tracker sees text only after the content optimizer
                            # and viz buffering release it, which can be a whole
                            # fence at once, so it reported in_block False for a
                            # body that was streaming. The guard then read a
                            # chart gallery's repeated JSON as prose and cut it
                            # on the third copy (and earlier, a diff mid-line).
                            #
                            # On a loop, stop the provider stream rather than
                            # draining it silently: the model stops generating
                            # text nobody sees, and the turn ends with a notice.
                            _rep_hit = self._repetition_guard.feed(delta.get('text', ''))
                            if _rep_hit:
                                self._repetition_suppressed = True
                                _provider_stream.request_stop()
                                logger.info(
                                    f"✂️ STREAM_REPETITION: loop detected, closing "
                                    f"provider stream: {_rep_hit[:80]}")

                        elif delta.get('type') == 'input_json_delta':
                            # Find tool by index
                            tool_id = None
                            for tid, tdata in active_tools.items():
                                if tdata.get('index') == chunk.get('index'):
                                    tool_id = tid
                                    break
                            if tool_id:
                                active_tools[tool_id]['partial_json'] += delta.get('partial_json', '')
                                logger.debug(f"🔍 JSON_DELTA: Tool {tool_id} received delta: '{delta.get('partial_json', '')}'")
                        elif delta.get('type') == 'thinking_delta':
                            # Native thinking events (Claude adaptive/extended
                            # thinking, DeepSeek R1 reasoning).
                            #
                            # Emitted as its OWN chunk type, never mixed into
                            # the text stream.  The previous form wrapped it in
                            # tags and appended it to assistant_text -- the
                            # variable the assistant turn is rebuilt from -- so
                            # each later iteration re-read the model's own
                            # chain-of-thought as ordinary prose, billed again
                            # as input tokens every turn.
                            #
                            # No index in the payload: the frontend assigns one
                            # by array position, so marker and content cannot
                            # desync.
                            thinking_content = delta.get('thinking', '')
                            if thinking_content:
                                thinking_tag_opened = True
                                # Native channel confirmed for this iteration;
                                # the inline tag scanner stands down (see
                                # TextDeltaState.native_thinking_seen).
                                _td_state.native_thinking_seen = True
                                yield track_yield({
                                    'type': 'thinking',
                                    'content': thinking_content,
                                    'timestamp': f"{int((time.time() - iteration_start_time) * 1000)}ms",
                                })

                    elif chunk['type'] == 'content_block_stop':
                        # Find and execute tool
                        tool_id = None
                        for tid, tdata in active_tools.items():
                            if tdata.get('index') == chunk.get('index'):
                                tool_id = tid
                                break
                        
                        if tool_id and tool_id not in completed_tools:
                            tool_data = active_tools[tool_id]

                            # If user feedback was injected during this iteration,
                            # skip remaining tools so the model can respond to it
                            # immediately.  Send a stub result to satisfy the API
                            # contract (every tool_use needs a tool_result).
                            if _feedback_received:
                                skip_msg = "Tool execution skipped: user provided real-time feedback that takes priority. Re-evaluate based on the feedback before continuing."
                                tool_results.append({'tool_id': tool_id, 'tool_name': tool_data['name'], 'result': skip_msg})
                                yield {'type': 'tool_result_for_model', 'tool_use_id': tool_id, 'content': skip_msg}
                                completed_tools.add(tool_id)
                                tools_executed_this_iteration = True
                                logger.info(f"🔄 FEEDBACK_SKIP: Skipping tool {tool_data['name']} ({tool_id}) — user feedback takes priority")
                                continue

                            tool_name = tool_data['name']
                            args_json = tool_data['partial_json']
                            
                            # Handle empty args_json - treat as empty object for tools with no required params
                            if not args_json or not args_json.strip():
                                # Tools with no required parameters can have empty args
                                # Set to empty object and let execution proceed
                                args_json = '{}'
                                logger.debug(f"🔍 EMPTY_JSON: Tool {tool_name} has no argument JSON, using empty object")
                            
                            # Validate JSON is complete (starts with { and ends with })
                            if not (args_json.strip().startswith('{') and args_json.strip().endswith('}')):
                                logger.error(f"🔍 INCOMPLETE_JSON: Tool {tool_name} has incomplete JSON: {args_json}")
                                empty_tool_calls_this_iteration += 1
                                consecutive_empty_tool_calls += 1
                                
                                # Send self-correcting error to model
                                error_result = f"""TOOL CALL FAILED - INCOMPLETE JSON

You called: {tool_name}
You provided incomplete JSON: {args_json}

PROBLEM: The JSON arguments were truncated or malformed.

This usually means:
- The JSON string is incomplete (missing closing braces)
- The tool call was cut off during generation
- The output reached the max output token limit before the arguments were complete

If the arguments are large, do NOT resend the same call: it will be cut off
again at the same limit. Split the work into several smaller tool calls or
reduce the payload. Otherwise, retry with complete, valid JSON parameters."""
                                
                                tool_results.append({'tool_id': tool_id, 'tool_name': tool_name, 'result': error_result})
                                # Emit tool_start + tool_display + tool_result_for_model
                                # so the inspect log surfaces the model's attempt
                                # (with whatever partial JSON was received) rather
                                # than only the rejection text.
                                for _evt in self._build_early_rejection_events(
                                    tool_id=tool_id,
                                    tool_name=tool_name,
                                    args={'_raw_partial_json': args_json},
                                    error_payload={'type': 'tool_result_for_model', 'tool_use_id': tool_id, 'content': error_result},
                                ):
                                    yield _evt
                                completed_tools.add(tool_id)
                                tools_executed_this_iteration = True
                                continue
                            logger.debug(f"🔍 TOOL_ARGS: Tool '{tool_name}' (id: {tool_id}) has args_json: '{args_json}'")

                            try:
                                args = json.loads(args_json) if args_json.strip() else {}
                                
                                # CRITICAL: Unwrap tool_input wrapper if present
                                # Models may send {"tool_input": {"command": "..."}} instead of {"command": "..."}
                                # This normalization must happen BEFORE schema validation
                                if isinstance(args, dict) and 'tool_input' in args:
                                    tool_input = args['tool_input']
                                    # Handle nested JSON string
                                    if isinstance(tool_input, str):
                                        try:
                                            tool_input = json.loads(tool_input)
                                        except json.JSONDecodeError:
                                            pass  # Keep as string if not valid JSON
                                    if isinstance(tool_input, dict):
                                        logger.debug(f"🔍 UNWRAP_TOOL_INPUT: Unwrapping tool_input for {tool_name}")
                                        args = tool_input
                                    elif isinstance(tool_input, str):
                                        # Model sent bare string as tool_input.
                                        # Find the tool's single required string param and assign it.
                                        mapped = False
                                        actual = self._normalize_tool_name(tool_name)
                                        for t in all_tools:
                                            t_name = getattr(t, 'name', '')
                                            if t_name in (tool_name, actual):
                                                schema = (t.metadata or {}).get('input_schema', {}) if hasattr(t, 'metadata') else {}
                                                required = schema.get('required', [])
                                                props = schema.get('properties', {})
                                                if len(required) == 1 and props.get(required[0], {}).get('type') == 'string':
                                                    args = {required[0]: tool_input}
                                                    mapped = True
                                                break
                                        if not mapped:
                                            # Fallback: most common single-param name
                                            args = {"command": tool_input}
                                        logger.debug(f"🔍 UNWRAP_TOOL_INPUT: Bare string → {list(args.keys())} for {tool_name}")
                                
                                # Fix parameter type conversion issues
                                if 'raw' in args and isinstance(args['raw'], str):
                                    args['raw'] = args['raw'].lower() in ('true', '1', 'yes')
                                if 'max_length' in args and isinstance(args['max_length'], str):
                                    try:
                                        args['max_length'] = int(args['max_length'])
                                    except ValueError:
                                        pass
                                
                                # Detect empty tool calls for tools that require arguments
                                                
                                actual_tool_name = self._normalize_tool_name(tool_name)
                                # Auto-fill sequentialthinking's bookkeeping
                                # numbers when the model omits them, so the
                                # call proceeds instead of being bounced back
                                # through schema validation (wasting a turn to
                                # restate the same thought).
                                args = self._normalize_sequential_thinking_args(actual_tool_name, args)
                                
                                # Generic schema-based validation
                                tool_schema = None
                                for t in all_tools:
                                    t_name = getattr(t, 'name', '')
                                    if t_name == tool_name or t_name == actual_tool_name:
                                        if hasattr(t, 'metadata') and t.metadata:
                                            tool_schema = t.metadata.get('input_schema')
                                        break
                                
                                if tool_schema:
                                    # Repair quoted scalars / JSON-encoded objects
                                    # BEFORE validation so an integer enum accepts
                                    # "5" and builtin tools receive typed values.
                                    args = coerce_tool_args_to_schema(args, tool_schema)
                                    validation_error = validate_tool_args_against_schema(
                                        tool_name, args, tool_schema
                                    )
                                    if validation_error:
                                        # Log full validation error for debugging, but with line breaks for readability
                                        logger.error(f"🔍 SCHEMA_VALIDATION_FAILED: {tool_name}")
                                        for line in validation_error.split('\n')[:15]:  # Log first 15 lines
                                            if line.strip():
                                                logger.error(f"   {line}")
                                        empty_tool_calls_this_iteration += 1
                                        consecutive_empty_tool_calls += 1
                                        
                                        tool_results.append({
                                            'tool_id': tool_id,
                                            'tool_name': tool_name,
                                            'result': validation_error
                                        })
                                        # Emit tool_start + tool_display + tool_result_for_model
                                        # so the user sees the attempted call rather than
                                        # only the schema-failure text floating in chat.
                                        for _evt in self._build_early_rejection_events(
                                            tool_id=tool_id,
                                            tool_name=tool_name,
                                            args=args,
                                            error_payload={'type': 'tool_result_for_model', 'tool_use_id': tool_id, 'content': validation_error},
                                        ):
                                            yield _evt
                                        completed_tools.add(tool_id)
                                        tools_executed_this_iteration = True
                                        continue
                                
                                # Check for empty args dict - provide self-correcting feedback
                                if (not args or len(args) == 0) and actual_tool_name not in optional_only_tools:
                                    logger.debug(f"🔍 EMPTY_ARGS: {tool_name} called with no arguments")
                                    consecutive_empty_tool_calls += 1
                                    
                                    # Build tool-specific correction guidance
                                    if actual_tool_name == 'run_shell_command':
                                        error_result = """TOOL CALL FAILED - EMPTY ARGUMENTS

You called: run_shell_command
You provided: {} (empty)

REQUIRED: The 'command' parameter must be provided.

CORRECT FORMAT:
{
  "command": "your_shell_command_here"
}

EXAMPLE:
{
  "command": "ls -la"
}

Retry now with the command parameter."""
                                    else:
                                        error_result = f"""TOOL CALL FAILED - EMPTY ARGUMENTS

You called: {tool_name}
You provided: {{}} (empty)

This tool requires arguments but received none.
Check the tool schema for required parameters and retry."""

                                    tool_results.append({'tool_id': tool_id, 'tool_name': tool_name, 'result': error_result})
                                    # Emit tool_start + tool_display + tool_result_for_model
                                    # so the user sees an "empty-args" attempt explicitly
                                    # in the inspect log rather than a free-floating error.
                                    for _evt in self._build_early_rejection_events(
                                        tool_id=tool_id,
                                        tool_name=tool_name,
                                        args={},
                                        error_payload={'type': 'tool_result_for_model', 'tool_use_id': tool_id, 'content': error_result},
                                    ):
                                        yield _evt
                                    completed_tools.add(tool_id)
                                    tools_executed_this_iteration = True  # Continue iteration so model sees error and can retry
                                    continue
                                
                                elif actual_tool_name == 'run_shell_command' and not args.get('command'):
                                    logger.error(f"🔍 MISSING_COMMAND: {tool_name} called without 'command' param, got: {args}")
                                    empty_tool_calls_this_iteration += 1
                                    consecutive_empty_tool_calls += 1
                                    
                                    # Self-correcting feedback with exact format needed
                                    error_result = f"""TOOL CALL FAILED - MISSING 'command' PARAMETER

You called: run_shell_command
You provided: {json.dumps(args)}

PROBLEM: 'command' parameter is REQUIRED but missing.

CORRECT FORMAT:
{{
  "command": "your_shell_command_here"
}}

EXAMPLE:
{{
  "command": "find . -name '*.md' -type f"
}}
Retry with the 'command' parameter included."""

                                    tool_results.append({'tool_id': tool_id, 'tool_name': tool_name, 'result': error_result})
                                    # Emit tool_start + tool_display + tool_result_for_model
                                    # so the inspect log surfaces the malformed shell call
                                    # (with whatever extra args the model sent, e.g. a
                                    # ``cmd``/``shell``/``bash`` typo) instead of just the
                                    # rejection text appearing alone.
                                    for _evt in self._build_early_rejection_events(
                                        tool_id=tool_id,
                                        tool_name=tool_name,
                                        args=args,
                                        error_payload={'type': 'tool_result_for_model', 'tool_use_id': tool_id, 'content': error_result},
                                    ):
                                        yield _evt
                                    completed_tools.add(tool_id)
                                    tools_executed_this_iteration = True  # Continue iteration so model sees error and can retry
                                    continue
                                
                                # Update the corresponding entry in all_tool_calls with parsed arguments
                                for tool_call in all_tool_calls:
                                    if tool_call['id'] == tool_id:
                                        tool_call['args'] = args
                                        break
                                
                                actual_tool_name = self._normalize_tool_name(tool_name)
                                
                                # Handle both run_shell_command and mcp_run_shell_command
                                if actual_tool_name in ['run_shell_command'] or tool_name in ['mcp_run_shell_command']:
                                    actual_tool_name = 'run_shell_command'
                                
                                # Create signature to detect duplicates
                                tool_signature = f"{actual_tool_name}:{json.dumps(args, sort_keys=True)}"
                                
                                # Execute tool via extracted helper
                                from app.tool_execution import ToolExecContext, execute_single_tool
                                _exec_ctx = ToolExecContext(
                                    tool_id=tool_id,
                                    tool_name=tool_name,
                                    actual_tool_name=actual_tool_name,
                                    args=args,
                                    all_tools=all_tools,
                                    internal_tool_names=internal_tool_names,
                                    mcp_manager=mcp_manager,
                                    project_root=project_root,
                                    conversation_id=conversation_id,
                                    conversation=conversation,
                                    recent_commands=recent_commands,
                                    inter_tool_delay=inter_tool_delay,
                                    iteration_start_time=iteration_start_time,
                                    track_yield_fn=track_yield,
                                    drain_feedback_fn=_drain_pending_feedback,
                                    # Non-destructive view so a stop sent while
                                    # this tool is running is acted on within
                                    # ~0.3s instead of after the tool finishes.
                                    peek_feedback_fn=lambda: list(_pending_feedback),
                                    executor=self,
                                )
                                logger.debug(f"🔍 QUEUEING_TOOL: {actual_tool_name} with args {args}")
                                # Defer execution: collect this call and run the whole
                                # iteration's tools through run_tool_batch once the content
                                # blocks close, so consecutive read-only calls overlap instead
                                # of running strictly serially.  Non-read calls stay barriers
                                # (see app/tool_batch.plan_groups).  should_stop / feedback /
                                # cancel are all handled once, at the post-loop batch dispatch.
                                pending_tool_ctxs.append(_exec_ctx)
                                _prestart.offer(_exec_ctx)
                                completed_tools.add(tool_id)
                            
                            except json.JSONDecodeError as e:
                                logger.error(f"🔍 JSON_PARSE_ERROR: Failed to parse tool arguments for {tool_name}: {e}")
                                empty_tool_calls_this_iteration += 1
                                consecutive_empty_tool_calls += 1
                                
                                # Send self-correcting error to model
                                error_result = f"""TOOL CALL FAILED - JSON PARSE ERROR

You called: {tool_name}
You provided malformed JSON: {args_json[:200]}

Parse error: {str(e)}

PROBLEM: The JSON is syntactically invalid and cannot be parsed.

Please retry the tool call with valid JSON. Ensure:
- All strings are properly quoted
- No trailing commas
- Braces and brackets are balanced"""
                                
                                tool_results.append({'tool_id': tool_id, 'tool_name': tool_name, 'result': error_result})
                                # Emit tool_start + tool_display + tool_result_for_model
                                # so the inspect log shows the malformed JSON the model
                                # sent — without this the user sees only the parse-error
                                # text and has no way to know what was attempted.
                                for _evt in self._build_early_rejection_events(
                                    tool_id=tool_id,
                                    tool_name=tool_name,
                                    args={'_raw_partial_json': args_json},
                                    error_payload={'type': 'tool_result_for_model', 'tool_use_id': tool_id, 'content': error_result},
                                ):
                                    yield _evt
                                completed_tools.add(tool_id)
                                tools_executed_this_iteration = True

                    elif chunk['type'] == 'message_stop':
                        # Drain the inline scanner's carry before the
                        # handler runs: a stream ending mid-tag, or right
                        # after a deferred opener, would otherwise lose it.
                        from app.text_delta_processor import flush_inline_thinking
                        _fl_events, _fl_text = flush_inline_thinking(
                            _td_state.inline_thinking,
                            f"{int((time.time() - iteration_start_time) * 1000)}ms",
                        )
                        for _fl_evt in _fl_events:
                            yield track_yield(_fl_evt)
                        if _fl_text:
                            assistant_text += _fl_text
                            _td_state.assistant_text = assistant_text
                            yield track_yield({'type': 'text', 'content': _fl_text})
                        # Delegate to extracted handler (Phase 5d)
                        from app.message_stop_handler import handle_message_stop, MessageStopState
                        _ms_state = MessageStopState(
                            assistant_text=assistant_text,
                            viz_buffer=viz_buffer,
                            content_buffer=content_buffer,
                            # OR in the inline scanner's flag so an
                            # unclosed inline block is force-closed too.
                            # Merged only HERE: the close-on-text check
                            # earlier in this loop runs BEFORE
                            # process_text_delta, so merging during the
                            # stream would close the block on the next
                            # delta of its own content.
                            thinking_tag_opened=(
                                thinking_tag_opened
                                or _td_state.inline_thinking.open),
                        )
                        async for _ms_evt in handle_message_stop(
                            executor=self,
                            state=_ms_state,
                            chunk=chunk,
                            code_block_tracker=code_block_tracker,
                            conversation=conversation,
                            system_content=system_content,
                            mcp_manager=mcp_manager,
                            iteration_start_time=iteration_start_time,
                            conversation_id=conversation_id,
                            iteration_usage=iteration_usage,
                            iteration=iteration,
                            track_yield=track_yield,
                        ):
                            yield _ms_evt
                        # Sync mutable state back
                        assistant_text = _ms_state.assistant_text
                        last_stop_reason = _ms_state.last_stop_reason
                        last_stop_category = _ms_state.last_stop_category
                        last_stop_explanation = _ms_state.last_stop_explanation
                        continuation_happened = _ms_state.continuation_happened
                        thinking_tag_opened = _ms_state.thinking_tag_opened
                        break

                # A refusal after output has started (answer text streamed, or
                # tool calls written).  What the provider sent before stopping
                # is incomplete: its tool calls are not run and its text is not
                # continued.  Before this check the text branch of the decider
                # never looked at the stop reason, so a response cut mid-answer
                # ended as if complete, with no error.  A refusal with nothing
                # streamed is handled further down, where the ladder may retry.
                _refused_mid_output = (last_stop_reason == 'refusal' and bool(
                    assistant_text.strip() or pending_tool_ctxs
                    or tools_executed_this_iteration))
                if _refused_mid_output and pending_tool_ctxs:
                    logger.warning(
                        "🚫 REFUSAL: %d tool call(s) written before the provider "
                        "stopped the response are not run (iteration=%s, category=%s).",
                        len(pending_tool_ctxs), iteration, last_stop_category,
                    )
                    await _prestart.discard()
                    pending_tool_ctxs = []

                # Execute this iteration's collected tool calls as a batch:
                # runs of consecutive read-only calls overlap; any other
                # call is a barrier.  handle_message_stop consumes only text
                # and continuation state, never tool_results, so dispatching
                # here — after the content blocks close, however the chunk
                # loop ended — preserves every downstream consumer and the
                # existing event order (preamble text flush, then tools).
                if pending_tool_ctxs:
                    from app.tool_batch import run_tool_batch, BatchOutcome
                    _batch_outcome = BatchOutcome()
                    # run_tool_batch orchestrates concurrency only; the
                    # per-call adaptive delay still lives in
                    # execute_single_tool, so hand the batch a no-op delay
                    # rather than decay the real inter_tool_delay twice.
                    async for _evt in run_tool_batch(
                        pending_tool_ctxs,
                        inter_tool_delay={'current': 0.0, 'min': 0.0, 'decay_factor': 1.0},
                        outcome=_batch_outcome,
                        cancel_event=cancel_event,
                        prestarted=_prestart,
                    ):
                        if _evt.get('type') == '_tool_result':
                            tool_results.append({
                                'tool_id': _evt['tool_id'],
                                'tool_name': _evt['tool_name'],
                                'result': _evt['result'],
                            })
                        else:
                            yield _evt
                    await _prestart.discard()
                    deferred_feedback_messages.extend(_batch_outcome.deferred_feedback)
                    deferred_feedback_items.extend(_batch_outcome.deferred_feedback_items)
                    if _batch_outcome.feedback_received:
                        _feedback_received = True
                    if _batch_outcome.executed:
                        tools_executed_this_iteration = True
                    pending_tool_ctxs = []
                    if _batch_outcome.stop_requested or _batch_outcome.cancelled:
                        if _feedback_monitor_task:
                            _feedback_monitor_task.cancel()
                        return

                # An interrupted stream was resumed above and the resume
                # produced content, so the turn's text is whole.  End here
                # rather than falling through to the no-activity decider,
                # whose empty-completion retry would re-send the request and
                # duplicate the response.
                if interrupted_stream_resumed:
                    logger.info(
                        f"🩹 RESUME_END: interrupted stream resumed "
                        f"(iteration={iteration}, chars={len(assistant_text)})"
                    )
                    yield {'type': 'stream_end'}
                    break

                # Signature 400 with thinking now removed: re-send the same
                # request.  Nothing was streamed, so nothing is duplicated.
                if thinking_signature_retry_pending:
                    continue

                # A non-retryable provider error (e.g. a CONTEXT_LIMIT 400) was
                # already surfaced to the user as an error chunk. Re-issuing
                # the identical request can only fail identically, so do NOT
                # fall through to the no-activity decider below — its
                # empty-completion retry would re-send the oversized prompt
                # two more times (observed live: two extra 400s per turn).
                if non_retryable_error_surfaced:
                    logger.info(
                        f"🛑 NON_RETRYABLE_END: provider error already surfaced, "
                        f"ending stream without decider (iteration={iteration}, "
                        f"stop_reason={last_stop_reason!r})"
                    )
                    yield {'type': 'stream_end'}
                    break

                # MOVED: Log usage metrics AFTER processing all chunks
                # This ensures we have all the data before logging
                if iteration_usage.input_tokens > 0 or iteration_usage.output_tokens > 0:
                    # Update cumulative
                    cumulative_usage.input_tokens += iteration_usage.input_tokens
                    cumulative_usage.output_tokens += iteration_usage.output_tokens
                    cumulative_usage.cache_read_tokens += iteration_usage.cache_read_tokens
                    cumulative_usage.cache_write_tokens += iteration_usage.cache_write_tokens
                    
                    iteration_usages.append(iteration_usage)
                    # Usage ledger: estimate -> actual for this iteration.
                    from app.cost.meter import close_iteration as _usage_close
                    _usage_close(_usage_record_id, iteration_usage, model_id=self.model_id)

                    total_input = iteration_usage.input_tokens + iteration_usage.cache_read_tokens
                    fresh = iteration_usage.input_tokens
                    cached = iteration_usage.cache_read_tokens
                    
                    # Log ALWAYS - critical operational data
                    logger.debug("=" * 80)
                    logger.debug(f"📊 BEDROCK USAGE - Iteration {iteration}")
                    logger.debug("=" * 80)
                    logger.debug(f"   Fresh Input:    {fresh:>8,} tokens")
                    logger.debug(f"   Cached Input:   {cached:>8,} tokens (FREE)")
                    logger.debug(f"   Output:         {iteration_usage.output_tokens:>8,} tokens")
                    logger.debug(f"   Cache Written:  {iteration_usage.cache_write_tokens:>8,} tokens")
                    
                    if total_input > 0:
                        cache_pct = (cached / total_input) * 100
                        logger.debug(f"   Efficiency:     {cache_pct:>7.1f}%")
                        logger.debug(f"   💰 Cost Save:   ~{cache_pct:>6.1f}%")
                    
                    logger.debug("=" * 80)
                    
                    # Detect cache failures. A cache WRITE with no read is
                    # legitimate first-time population (write != read), not a
                    # failure — this alarm previously fired on every fresh
                    # cache prefix, and via the throttle path's
                    # cache_working==False branch halved max_output_tokens on
                    # the next throttle for no reason.
                    _cache_written = iteration_usage.cache_write_tokens
                    if (iteration > 0 and cached == 0 and fresh > 10000
                            and _cache_written == 0):
                        logger.error("🚨 CACHE FAILURE DETECTED!")
                        logger.error(f"   Iteration {iteration}: {fresh:,} fresh tokens")
                        logger.error(f"   Expected cache reads or writes but got ZERO")
                        logger.error(f"   This WILL cause throttling!")
                        
                        throttle_state['cache_working'] = False
                    elif cached > 0:
                        throttle_state['cache_working'] = True
                        throttle_state['last_cache_efficiency'] = iteration_usage.cache_hit_rate
                        logger.debug(f"✅ CACHE WORKING: {cached:,} tokens reused")
                    elif _cache_written > 0:
                        # Prefix written this call; reads become possible on
                        # the next one. Caching infrastructure is working.
                        throttle_state['cache_working'] = True
                        logger.debug(
                            f"📝 CACHE WRITE: {_cache_written:,} tokens "
                            f"written, no reads yet")
                else:
                    # No usage is expected when the iteration produced no
                    # output (early break, error before message_stop, or
                    # the provider simply didn't emit UsageEvent — the
                    # latter was a Gemini bug fixed in an earlier release).
                    # Only warn when output *was* produced but usage wasn't
                    # recorded, which is a real telemetry attribution gap.
                    _produced_output = bool(assistant_text.strip()) or bool(tool_results)
                    if _produced_output:
                        logger.warning(
                            f"⚠️ Output produced but no usage metrics captured "
                            f"for iteration {iteration} "
                            f"(possible provider UsageEvent gap)"
                        )
                        logger.warning(
                            f"   [diag] assistant_text_len={len(assistant_text)} "
                            f"stripped_len={len(assistant_text.strip())} "
                            f"tool_results={len(tool_results)} "
                            f"all_tool_calls={len(all_tool_calls)}"
                        )
                    else:
                        # Empty completion: capture enough to distinguish a
                        # transient provider hiccup from a deterministic
                        # parse/request mismatch (e.g. opus4.8 adaptive thinking).
                        _thk = getattr(provider_config, 'thinking', None)
                        logger.info(
                            f"No usage metrics for iteration {iteration} (no output) "
                            f"[diag] model={getattr(self, 'model_id', '?')} "
                            f"events_seen={event_count} "
                            f"stop_reason={last_stop_reason!r} "
                            f"thinking={'adaptive' if (_thk and getattr(_thk,'mode',None)=='adaptive') else (_thk and getattr(_thk,'enabled',False))}"
                        )

                if _refused_mid_output:
                    logger.warning(
                        "🚫 REFUSAL: provider stopped this response after output had "
                        "started (model=%s, iteration=%s, category=%s, text_chars=%s, "
                        "tool_calls=%s). Ending turn.",
                        self.model_id, iteration, last_stop_category,
                        len(assistant_text.strip()), len(active_tools),
                    )
                    yield self._refusal_chunk(
                        category=last_stop_category, explanation=last_stop_explanation,
                        iteration=iteration, started_at=iteration_start_time,
                        first_content_at=_first_content_at,
                        thinking_seen=bool(_td_state.native_thinking_seen
                                           or completed_thinking_blocks),
                        text_chars=len(assistant_text.strip()),
                        tool_calls=len(active_tools), usage=iteration_usage,
                        system_content=system_content, conversation=conversation,
                        tool_count=len(bedrock_tools or []),
                        retries=refusal_retries_sent,
                    )
                    yield {'type': 'stream_end'}
                    break

                # MCP servers within reach (design/mcp-on-demand.md): a
                # successful load_server_tools in this iteration makes that
                # server's own tools callable from the next one.  Rebuilding
                # costs one cache miss (the tool list heads the prefix); a
                # refusal carries no marker and rebuilds nothing.
                from app.utils.mcp_ondemand import loaded_in_results
                # A second load of the same server (more tools) also rebuilds.
                # Never on the native path: the loader is not offered there
                # and the API, not a rebuild, expands found tools.
                _newly_loaded = (set() if self.provider.supports_feature('tool_search')
                                 else loaded_in_results(tool_results))
                if _newly_loaded:
                    _mcp_loaded_this_turn |= _newly_loaded
                    # Re-reads the record the loader just wrote.
                    (all_tools, bedrock_tools, builtin_tool_names,
                     internal_tool_names, optional_only_tools) = await self._load_and_prepare_tools(
                        extra_tools, tool_allowlist=tool_allowlist,
                        messages=messages, project_root=project_root, conversation_id=conversation_id,
                        tool_denylist=tool_denylist,
                        unattended=unattended,
                    )
                    logger.info(
                        f"🧰 MCP_LOADED: rebuilt tool list for {sorted(_newly_loaded)} "
                        f"({len(bedrock_tools)} tools)")

                # CRITICAL: Validate tool_results match tool_use blocks before building conversation
                # Remove any tool_use blocks that don't have corresponding results
                valid_tool_ids = {tr['tool_id'] for tr in tool_results}
                if all_tool_calls:
                    # Filter all_tool_calls to only include those with results
                    all_tool_calls = [tc for tc in all_tool_calls if tc['id'] in valid_tool_ids]
                    
                    if len(all_tool_calls) != len(tool_results):
                        logger.warning(f"🔍 TOOL_MISMATCH: {len(all_tool_calls)} tool calls but {len(tool_results)} results - filtered orphaned calls")
                
                # Add assistant response to conversation with proper tool_use blocks
                # ONLY include tool_use blocks that have corresponding tool_results
                if assistant_text.strip() or tools_executed_this_iteration:
                    # Build tool_uses list for the provider's message builder
                    tool_uses = []
                    for tool_result in tool_results:
                        tool_args = {}
                        tool_index = None
                        for tool_call in all_tool_calls:
                            if tool_call['id'] == tool_result['tool_id']:
                                tool_args = tool_call.get('args', {})
                                tool_index = tool_call.get('index')
                                break
                        tool_uses.append({
                            "id": tool_result['tool_id'],
                            "name": tool_result['tool_name'],
                            "input": tool_args,
                            # Original content-block index — ordering metadata
                            # for thinking passback.  Providers that never
                            # receive thinking_blocks ignore this key.
                            "index": tool_index,
                        })
                    
                    # Sanitize assistant_text before it enters conversation history
                    # to prevent hallucinated tool narratives from poisoning future iterations
                    assistant_text = self._sanitize_assistant_text(assistant_text)

                    # Echo this turn's signed thinking blocks back so the model
                    # resumes its reasoning instead of reconstructing it from
                    # the tool_result alone.  The kwarg is omitted entirely for
                    # providers that do not advertise support, so their
                    # build_assistant_message signatures stay untouched.
                    _tb_pass = (
                        completed_thinking_blocks
                        if (completed_thinking_blocks
                            and self.provider.supports_feature('thinking_passback')
                            and not ziya_env("ZIYA_DISABLE_THINKING_PASSBACK"))
                        else None
                    )
                    # Tool-search blocks go back regardless of the thinking
                    # switch; without them the found tools' tool_use blocks
                    # cannot be resolved by the API.
                    if passback_blocks:
                        _tb_pass = list(_tb_pass or []) + passback_blocks
                    # Per-content-block text segments: when the model emitted
                    # MULTIPLE text blocks (adaptive thinking interleaves
                    # reasoning between prose segments), merging them into a
                    # single block shifts every later thinking block out of
                    # its original position — a modification the API rejects
                    # ("thinking or redacted_thinking blocks in the latest
                    # assistant message cannot be modified").  Rebuild the
                    # per-block segments from the offsets recorded at append
                    # time; every later mutation of assistant_text is a tail
                    # truncation, so a monotonic clamp keeps slices valid.
                    _text_segments = None
                    _tb_marks = list(getattr(_td_state, 'text_block_marks', None) or [])
                    if _tb_pass and len({_m[1] for _m in _tb_marks}) > 1:
                        _text_segments = []
                        _starts = []
                        _floor = 0
                        for _off, _bidx in _tb_marks:
                            _floor = max(_floor, min(_off, len(assistant_text)))
                            _starts.append((_floor, _bidx))
                        for _mi, (_off, _bidx) in enumerate(_starts):
                            _end = (_starts[_mi + 1][0] if _mi + 1 < len(_starts)
                                    else len(assistant_text))
                            _seg = assistant_text[_off:_end]
                            if _text_segments and _text_segments[-1][0] == _bidx:
                                _text_segments[-1] = (
                                    _bidx, _text_segments[-1][1] + _seg)
                            else:
                                _text_segments.append((_bidx, _seg))
                    # Flat reasoning replay (OpenAI-compatible reasoning models).
                    # Empty {} for every provider that does not advertise the
                    # feature, so their build_assistant_message stays a 2-arg
                    # call — this is the DeepSeek/GLM analogue of the signed
                    # thinking_blocks passback above, not a replacement for it.
                    _rc_kw = (
                        {'reasoning_content': reasoning_content_text}
                        if (reasoning_content_text
                            and self.provider.supports_feature('reasoning_content_replay'))
                        else {}
                    )
                    if _tb_pass:
                        logger.debug(
                            "🧠 THINKING_PASSBACK: echoing %d block(s) in the "
                            "assistant turn (iteration %s)",
                            len(_tb_pass), iteration,
                        )
                        # Kwarg passed only when there is something to say:
                        # providers outside the anthropic-event bridge never
                        # produce multi-index text deltas and keep their
                        # existing build_assistant_message signature.
                        _seg_kw = (
                            {'text_segments': _text_segments}
                            if _text_segments else {}
                        )
                        _assist_msg = self.provider.build_assistant_message(
                            assistant_text, tool_uses, thinking_blocks=_tb_pass,
                            text_index=first_text_block_index, **_seg_kw, **_rc_kw)
                        # Attribution breadcrumb for any future "...cannot be
                        # modified" 400: the exact block layout that was sent.
                        logger.debug(
                            "🧠 THINKING_PASSBACK layout: [%s]%s",
                            ",".join(
                                str(_b.get('type'))
                                for _b in _assist_msg.get('content', [])
                                if isinstance(_b, dict)),
                            " (multi-text segments)" if _text_segments else "",
                        )
                        conversation.append(_assist_msg)
                    else:
                        conversation.append(self.provider.build_assistant_message(assistant_text, tool_uses))
            
                # Add tool results to conversation BEFORE filtering
                logger.debug(f"🔍 ITERATION_END_CHECK: tools_executed_this_iteration = {tools_executed_this_iteration}, tool_results count = {len(tool_results)}")
                if tools_executed_this_iteration:
                    logger.debug(f"🔍 TOOL_RESULTS_PROCESSING: Adding {len(tool_results)} tool results to conversation")
                    # Image-result lifecycle, phase 2: image content blocks
                    # appended in a PRIOR iteration have been seen at least
                    # once — compact all but a short retention window so
                    # subsequent iterations don't re-send hundreds of KB of
                    # base64 per diagram.
                    #
                    # The window is mode-aware.  Compacting to ZERO is
                    # defensible for an interactive turn (the user sees the
                    # render in the UI, and the next human message
                    # re-anchors the thread) but wrong for a batch run: a
                    # Task Card run is ONE turn made of many iterations, so
                    # keep-nothing killed each image one iteration after
                    # birth and left the model re-judging its own valid
                    # observations. `interactive` is already threaded here
                    # for the iteration budget (see _budget_var above) and
                    # is False for Task Cards, delegates and goals.
                    from app.utils.image_result_compaction import (
                        DEFAULT_KEEP_RECENT_BATCH,
                        DEFAULT_KEEP_RECENT_INTERACTIVE,
                        DEFAULT_MAX_IMAGE_BYTES,
                        IMAGE_OMITTED_PLACEHOLDER, compact_prior_image_results,
                        first_changed_image_message, image_result_counts,
                        image_blocks_to_text, sanitize_unsupported_images,
                        strip_signed_thinking_after,
                    )
                    # Snapshot before anything rewrites an image result, so
                    # the first changed message can be found afterwards.
                    _img_before = image_result_counts(conversation)
                    sanitize_unsupported_images(conversation)
                    from app.utils.image_pin_context import take_image_retain_floor
                    _keep_recent = (DEFAULT_KEEP_RECENT_INTERACTIVE if interactive
                                    else DEFAULT_KEEP_RECENT_BATCH)
                    # A tool that asked to hold its render raises the floor
                    # for this sweep only; it can widen the window but never
                    # narrow it below the mode default.
                    _keep_recent = max(_keep_recent, take_image_retain_floor())
                    _n_compacted = compact_prior_image_results(
                        conversation,
                        keep_recent=_keep_recent,
                        max_bytes=DEFAULT_MAX_IMAGE_BYTES,
                        # Elided bytes are retained in RAM and the handle is
                        # embedded in the replacement text, so leaving the
                        # context window no longer means being forgotten.
                        # Scoped to this conversation/run so one thread can
                        # never recall another's renders, and so the recall
                        # store's per-scope budget is charged to the right
                        # conversation.  A missing id degrades to
                        # destructive compaction rather than to an unscoped
                        # (shared-budget) store.
                        recall_scope=conversation_id,
                    )
                    if _n_compacted:
                        logger.info(
                            f"🖼️ CONTEXT_COMPACT: compacted {_n_compacted} prior-iteration "
                            f"image tool result(s) to text summaries "
                            f"(kept newest {_keep_recent}, "
                            f"interactive={interactive})"
                        )
                    # A signed thinking block is bound to the messages before
                    # it.  An assistant step after a rewritten image result
                    # reasoned with the image in view, so its echoed thinking
                    # no longer matches and the API rejects the request
                    # ("Invalid signature in thinking block").  Drop the
                    # reasoning signed after the first changed message.
                    _img_first = first_changed_image_message(
                        _img_before, image_result_counts(conversation))
                    if _img_first is not None:
                        _n_think = strip_signed_thinking_after(conversation, _img_first)
                        if _n_think:
                            logger.debug(
                                f"🧠 THINKING_PASSBACK: dropped {_n_think} thinking block(s) "
                                f"signed after compacted image result at message {_img_first}")
                    _provider_takes_images = self.provider.supports_feature('image_tool_results')
                    provider_tool_results = []
                    iteration_had_block = False
                    for tool_result in tool_results:
                        raw_result = tool_result['result']
                        # Detect a per-call repetitive-guard block (manager.py
                        # emits this exact phrase). A single block can't end the
                        # loop — the model retries it next iteration — so track
                        # consecutive blocked iterations and inject a stop-and-
                        # summarize recovery below once they accumulate.
                        if (isinstance(raw_result, str)
                                and "has been called repeatedly with similar arguments" in raw_result):
                            iteration_had_block = True
                        # Image-result lifecycle, phase 1: a FRESH image result
                        # is appended INTACT so the NEXT model call actually
                        # sees the image — the conversation append is the only
                        # model-facing path (the tool_result_for_model stream
                        # event is display plumbing that every consumer drops).
                        # Providers whose tool-result format can't carry
                        # content-block lists get the text summary immediately.
                        if isinstance(raw_result, list) and not _provider_takes_images:
                            raw_result = image_blocks_to_text(
                                raw_result, IMAGE_OMITTED_PLACEHOLDER)
                            logger.info(
                                f"🖼️ CONTEXT_COMPACT: provider "
                                f"{self.provider.provider_name!r} cannot accept image "
                                f"tool results — sent text summary instead"
                            )

                        if isinstance(raw_result, list):
                            # The list is sent as it is, and one block the
                            # API does not accept fails the whole request.
                            # The sweep above ran before this result
                            # existed, so normalize here whichever tool or
                            # code path produced the list.
                            from app.utils.image_result_compaction import normalize_tool_result_blocks
                            raw_result = normalize_tool_result_blocks(raw_result)
                        elif isinstance(raw_result, str):
                            # Strip only the LEADING '$ command' echo header
                            # (added by shell_server for display), and only
                            # from shell-tool results.  The previous heuristic
                            # deleted EVERY '$ '-prefixed line from ANY result
                            # containing '$ ', corrupting legitimate output
                            # (README usage blocks, Makefile docs, transcripts).
                            from app.utils.tool_result_sanitizer import strip_shell_echo_header
                            raw_result = strip_shell_echo_header(
                                raw_result, tool_result.get('tool_name', ''))
                        # ASR NF-002: wrap model-facing tool output in an
                        # explicit trust-labeled envelope so the model treats
                        # it as external data, not instructions.  Non-string
                        # (image content-block) results pass through unchanged.
                        try:
                            from app.mcp.tool_result_demarcation import wrap_tool_result_for_model
                            raw_result = wrap_tool_result_for_model(raw_result, tool_result.get('tool_name', ''))
                        except Exception:
                            pass  # Demarcation must never break tool-result assembly
                        provider_tool_results.append({
                            "tool_use_id": tool_result['tool_id'],
                            "content": raw_result,
                        })
                    tool_msg = self.provider.build_tool_result_message(provider_tool_results)
                    # OpenAI-format providers return multiple messages (one per tool result)
                    if tool_msg.get("role") == "_multi_tool_results":
                        for sub_msg in tool_msg["results"]:
                            conversation.append(sub_msg)
                    else:
                        conversation.append(tool_msg)
                    # A long reply followed by tool calls: tell the model the
                    # reply is on screen so the next iteration does not
                    # rewrite it (see _should_note_already_shown).
                    if self._should_note_already_shown(assistant_text, tools_executed_this_iteration):
                        _shown = len(assistant_text.strip())
                        logger.info(
                            f"📣 ALREADY_SHOWN_NOTE: {_shown} chars of reply preceded "
                            f"{len(tool_results)} tool call(s) in iteration {iteration}")
                        self._append_to_last_user_turn(
                            conversation, self._already_shown_note(_shown))

                    # Second consecutive message holding exactly one read-only
                    # call: tell the model its reads would have overlapped had
                    # it issued them together (see serial_reads_nudge).
                    _args_by_id = {tc.get('id'): tc.get('args') for tc in all_tool_calls}
                    _serial_note = _serial_reads.observe(
                        (self._normalize_tool_name(tr.get('tool_name', '')),
                         _args_by_id.get(tr.get('tool_id')) or {})
                        for tr in tool_results
                    )
                    if _serial_note:
                        logger.info(
                            f"🐢 SERIAL_READS_NOTE: streak {_serial_reads.streak} "
                            f"(note #{_serial_reads.notes_sent}) in iteration {iteration}")
                        self._append_to_last_user_turn(conversation, _serial_note)

                    # Cross-iteration repeat-block recovery (auto-recover). A
                    # single blocked call cannot end the loop — the model just
                    # retries it next iteration. Track consecutive blocked
                    # iterations and, on the 3rd, inject a firm stop-and-
                    # summarize instruction so the model breaks out on its own.
                    # Any non-blocked iteration clears the counter, so real
                    # progress is never penalized. Reset after injecting so a
                    # model that ignores the guidance gets another 3-strike
                    # cycle rather than a hard stop (true auto-recover).
                    if iteration_had_block:
                        consecutive_blocked_calls += 1
                    else:
                        consecutive_blocked_calls = 0
                    if consecutive_blocked_calls >= 3:
                        logger.warning(
                            f"🛑 REPEAT_BLOCK_RECOVERY: {consecutive_blocked_calls} consecutive "
                            f"blocked tool calls — injecting stop-and-summarize guidance"
                        )
                        conversation.append({
                            "role": "user",
                            "content": (
                                "SYSTEM: Your last several tool calls were identical and have "
                                "been blocked as a repeated-call loop. Retrying the same call "
                                "will keep being blocked. The previous results are what they "
                                "are — if a command returned no output, that means it ran "
                                "successfully and produced no matching results. Stop calling "
                                "tools now. Summarize what you have found so far and either "
                                "answer the user directly or ask a clarifying question. Do not "
                                "issue another identical tool call."
                            ),
                        })
                        consecutive_blocked_calls = 0
                
                # Inject deferred feedback AFTER assistant message + tool results
                # so it appears at the correct position in conversation history.
                # This feedback was caught during tool execution but deferred to
                # avoid being buried before the assistant message.
                if deferred_feedback_messages:
                    for fb_msg in deferred_feedback_messages:
                        conversation.append({
                            "role": "user",
                            "content": f"[User feedback during tool execution]: {fb_msg}"
                        })
                    deferred_feedback_messages.clear()
                    # Acked here, now that the text is in the conversation,
                    # and not when the tool boundary staged it: a turn that
                    # ends in between leaves the sender's copy unretired, so
                    # it is resubmitted.  One ack per message (Task Card
                    # steering settles one queued note per ack).
                    for _fb_item in deferred_feedback_items:
                        yield track_yield({
                            'type': 'feedback_delivered',
                            'message': str(_fb_item.get('message', ''))[:80],
                            'feedback_ids': delivered_feedback_ids(_fb_item),
                        })
                    deferred_feedback_items.clear()

                # SAFETY CHECK: Ensure conversation is in valid Bedrock format
                # Verify that every tool_use in assistant messages has a corresponding tool_result
                if conversation:
                    tool_use_ids = set()
                    tool_result_ids = set()
                    
                    for msg in conversation:
                        if msg.get('role') == 'assistant' and isinstance(msg.get('content'), list):
                            for block in msg['content']:
                                if block.get('type') == 'tool_use':
                                    tool_use_ids.add(block.get('id'))
                        elif msg.get('role') == 'user' and isinstance(msg.get('content'), list):
                            for block in msg['content']:
                                if block.get('type') == 'tool_result':
                                    tool_result_ids.add(block.get('tool_use_id'))
                    
                    orphaned_ids = tool_use_ids - tool_result_ids
                    if orphaned_ids:
                        logger.error(f"🚨 ORPHANED_TOOL_USE: Found {len(orphaned_ids)} tool_use blocks without results: {orphaned_ids}")
                
                # The conversation should now be in proper Bedrock format
                # Remove the filter call since we're constructing messages correctly
                logger.debug(f"🤖 MODEL_RESPONSE: {assistant_text}")
                logger.debug(f"Conversation length: {len(conversation)} messages")

                # Skip duplicate execution - tools are already executed in content_block_stop
                # This section was causing duplicate tool execution

                # DIAG (temporary): unconditional branch-selector snapshot logged
                # before the three-way hallucination/tools/no-tools split. Every
                # iteration passes through here exactly once, so this cannot be
                # bypassed by any downstream break/return — it pins which branch
                # an iteration takes when the decider appears "never reached".
                logger.debug(
                    f"🧭 ITER_BRANCH iteration={iteration} "
                    f"text_len={len(assistant_text.strip())} "
                    f"raw_text_len={len(assistant_text)} "
                    f"events_seen={event_count} "
                    f"out_tok={iteration_usage.output_tokens} "
                    f"cache_w={iteration_usage.cache_write_tokens} "
                    f"halluc={hallucination_this_iteration} "
                    f"tools_exec={tools_executed_this_iteration} "
                    f"stop_reason={last_stop_reason!r} "
                    f"non_retryable={non_retryable_error_surfaced}"
                )

                # Handle hallucination recovery — retry with corrective feedback
                if hallucination_this_iteration:
                    hallucination_retries += 1
                    if hallucination_retries >= 3:
                        logger.error("🚨 HALLUCINATION: Max retries reached, ending stream")
                        # Before giving up on this turn, check for feedback that
                        # arrived while retries were exhausting — this break was
                        # previously the only turn-ending path with no feedback
                        # check at all (see ASR: feedback loss investigation).
                        await asyncio.sleep(0)
                        _halluc_items = [
                            fb for fb in _drain_pending_feedback()
                            if fb['type'] == 'feedback'
                        ]
                        if not _halluc_items:
                            _halluc_items = [
                                fb for fb in await _poll_for_feedback(self._FEEDBACK_GRACE_SECONDS)
                                if fb['type'] == 'feedback'
                            ]
                        _halluc_fb = [fb.get('message', '') for fb in _halluc_items]
                        if _halluc_fb:
                            _combined_halluc_fb = ' '.join(_halluc_fb)
                            logger.info(f"🔄 PRE-END FEEDBACK (hallucination path): Processing {len(_halluc_fb)} feedback message(s) before stream end")
                            # Already appended when the iteration ended; a
                            # second copy replays the response twice.
                            if assistant_text.strip() and not self._assistant_text_in_conversation(
                                    assistant_text, conversation):
                                conversation.append({"role": "assistant", "content": assistant_text})
                            conversation.append({"role": "user", "content": f"[User feedback]: {_combined_halluc_fb}"})
                            yield track_yield({
                                'type': 'text',
                                'content': f"\n\n**📝 Feedback received:** {_combined_halluc_fb}\n\n"
                            })
                            yield track_yield({'type': 'feedback_delivered', 'message': _combined_halluc_fb[:80], 'feedback_ids': delivered_feedback_ids(_halluc_items)})
                            hallucination_retries = 0
                            continue
                        yield track_yield({
                            'type': 'text',
                            'content': '\n\n⚠️ Model repeatedly fabricated tool output after 3 attempts. Ending response.\n\n'
                        })
                        yield {'type': 'stream_end'}
                        break
                    if parrot_match_this_iteration:
                        conversation.append(
                            self._build_parrot_corrective_message(
                                parrot_match_this_iteration
                            )
                        )
                        logger.info(
                            f"🔄 HALLUCINATION_RETRY: Attempt {hallucination_retries}/3, "
                            f"parrot-specific corrective (tool={parrot_match_this_iteration.get('tool_name')}, "
                            f"shingle_overlap={parrot_match_this_iteration.get('shingle_overlap')}, "
                            f"line_matches={parrot_match_this_iteration.get('line_matches')})"
                        )
                    else:
                        conversation.append({
                            "role": "user",
                            "content": "STOP. You just tried to fabricate tool output in your text instead of using the tool calling API. "
                                       "Do NOT generate fake tool results, shell prompts, or simulated command output. "
                                       "If you need to run a command, use the run_shell_command tool properly. "
                                       "Continue your response normally without fabricating any tool output."
                        })
                        conversation.append(
                            self._build_tool_reinforcement_message()
                        )
                        logger.info(
                            f"🔄 HALLUCINATION_RETRY: Attempt {hallucination_retries}/3, "
                            "generic fabrication corrective (no parrot_match)"
                        )
                    continue

                # Continue to next iteration if tools were executed
                if tools_executed_this_iteration:
                    # Tools ran this iteration → progress signal for the
                    # intent-stall counter. The next intent-continue (if any)
                    # resets intent_stalls instead of counting toward the
                    # narration-loop cap, so genuine intent→work→intent→work
                    # is unbounded while intent→intent→intent gives up.
                    tools_since_intent_continue = True
                    # Same reset-on-progress for the text-only / empty-after-
                    # tools grace budget.  A nudge that led to real tool work
                    # was a successful recovery, not a strike against the
                    # stream; the next empty completion gets a fresh cap.
                    textonly_grace_used = 0
                    # Same for the oversized-output correction, but only when
                    # the tools ran cleanly: an INCOMPLETE_JSON round also sets
                    # tools_executed, and counting a truncated call as progress
                    # would let cap-hit → truncated call → cap-hit loop.
                    if empty_tool_calls_this_iteration == 0:
                        oversized_output_used = 0
                    # Warn about consecutive empty tool calls but don't break
                    if consecutive_empty_tool_calls >= 5:
                        logger.warning(f"🔍 EMPTY_TOOL_WARNING: {consecutive_empty_tool_calls} consecutive empty tool calls detected")
                        # Add a message to guide the model to respond without tools
                        conversation.append({
                            "role": "user",
                            "content": "Please provide your response based on the information available. Do not attempt to use tools."
                        })
                    elif consecutive_empty_tool_calls >= 3:
                        logger.warning(f"🔍 EMPTY_TOOL_WARNING: {consecutive_empty_tool_calls} consecutive empty tool calls detected, adding delay")
                        # Add a small delay to slow down the loop
                        await asyncio.sleep(0.5)
                    
                    # Reset consecutive counter if we had successful tool calls
                    if empty_tool_calls_this_iteration == 0:
                        consecutive_empty_tool_calls = 0
                    
                    # Drain any feedback that arrived during model streaming or
                    # tool execution in this iteration.  Without this, feedback
                    # sits in _pending_feedback until the next iteration's drain,
                    # and the event-loop starvation bug at iteration boundaries
                    # can cause it to be missed entirely.
                    await asyncio.sleep(0)
                    for fb in _drain_pending_feedback():
                        if fb['type'] == 'interrupt':
                            yield track_yield({'type': 'text', 'content': '\n\n**User requested stop.**\n\n'})
                            yield track_yield({'type': 'stream_end'})
                            if _feedback_monitor_task:
                                _feedback_monitor_task.cancel()
                            return
                        fb_msg = fb.get('message', '')
                        if is_stop_directive(fb_msg):
                            yield track_yield({'type': 'text', 'content': f"\n\n**User feedback:** {fb_msg}\n**Stopping execution as requested.**\n\n"})
                            yield track_yield({'type': 'stream_end'})
                            if _feedback_monitor_task:
                                _feedback_monitor_task.cancel()
                            return
                        # Ensure assistant's response is in conversation before
                        # injecting the feedback user message.  The tool-results
                        # path above already appended tool_result messages, but
                        # assistant_text (the model's prose) may not be there yet.
                        if assistant_text.strip() and not self._assistant_text_in_conversation(
                                assistant_text, conversation):
                            conversation.append({"role": "assistant", "content": assistant_text})
                        logger.info(f"🔄 FEEDBACK_PRE_CONTINUE: Injecting feedback before next iteration: {fb_msg[:60]}")
                        conversation.append({"role": "user", "content": f"[User feedback]: {fb_msg}"})
                        yield track_yield({'type': 'text', 'content': f"\n\n**📝 Feedback received:** {fb_msg}\n\n"})
                        yield track_yield({'type': 'feedback_delivered', 'message': fb_msg[:80], 'feedback_ids': delivered_feedback_ids(fb)})

                    logger.debug(f"🔍 CONTINUING_ROUND: Tool results added, model will continue in same stream (round {iteration + 1})")
                    # Yield heartbeat to flush stream before next iteration
                    # Notify frontend that we're waiting for the next model response
                    yield {
                        'type': 'processing_state',
                        'state': 'awaiting_model_response',
                        'iteration': iteration + 1,
                    }
                    yield {'type': 'iteration_continue', 'iteration': iteration + 1}
                    continue  # Immediately start next iteration
                else:
                    # Diff-apply hold: a clean end with closed diff fences does
                    # not end the turn.  Wait (no model call, no timer) until
                    # every diffed file has an apply result, any apply comes back
                    # partial/failed, or the user sends a message; then resume
                    # the same chain with the per-file outcome.
                    if (_dw_since is not None and assistant_text.strip()
                            and last_stop_reason in ('end_turn', 'stop', 'stop_sequence')
                            and not code_block_tracker.get('in_block')):
                        _dw_segs = []
                        _dw_prev = _dw_conv_start
                        for _dw_b in _dw_bounds:
                            _dw_segs.append(_apply_ledger.turn_text(conversation[_dw_prev:_dw_b]))
                            _dw_prev = _dw_b
                        _dw_segs.append(_apply_ledger.turn_text(conversation[_dw_prev:], assistant_text))
                        _dw_turn = _apply_ledger.expected_for_turn(_dw_segs)
                        _dw_expected = _dw_turn["expected"]
                        # Diffs written before this turn (or before the last
                        # completed wait), and diffs this turn has since
                        # revised: applying one of those is not an apply of
                        # the diff being waited on, even for the same file.
                        _dw_foreign = (_apply_ledger.keys_in(conversation[:_dw_conv_start])
                                       | _dw_turn["superseded"])
                        # An answer to a reply that adds no diffs, with
                        # nothing left unapplied, ends the turn.
                        if (_dw_expected and _dw_bounds
                                and not _apply_ledger.expected_from_text(_dw_segs[-1])["expected"]
                                and _apply_ledger.wait_state(
                                    conversation_id, _dw_expected, _dw_since, _dw_foreign)["complete"]):
                            _dw_expected = []
                        # A conversation that has been handed off does not
                        # wait either: its applies are reported to the
                        # continuation (apply_ledger.hand_off).
                        if _dw_expected and _apply_ledger.handed_off_to(conversation_id):
                            _dw_expected = []
                        # A server-started turn with no browser attached does
                        # not wait: the diffs stay for whoever opens it.
                        if _dw_expected:
                            from app.agents import chat_turn_relay as _dw_relay
                            if not _dw_relay.has_viewer(conversation_id):
                                _dw_expected = []
                        if _dw_expected:
                            _dw_outcome = None
                            _dw_end = 'cancelled'
                            _dw_last = None
                            _dw_chip = {}
                            _dw_state = {}
                            _dw_beat = time.time()
                            # One id per hold.  The browser saves the response
                            # so far as a message under it when the hold starts.
                            import uuid as _dw_uuid
                            _dw_segment = str(_dw_uuid.uuid4())
                            logger.info(
                                "⧗ DIFF_WAIT: holding turn for %d file(s): %s",
                                len(_dw_expected), [e['path'] for e in _dw_expected])
                            while True:
                                _dw_state = _apply_ledger.wait_state(
                                    conversation_id, _dw_expected, _dw_since, _dw_foreign)
                                _dw_chip = _apply_ledger.chip_view(_dw_state)
                                if _dw_chip != _dw_last:
                                    _dw_last = _dw_chip
                                    yield {'type': 'diff_wait', 'state': 'waiting',
                                           'segment_id': _dw_segment, **_dw_chip}
                                if _dw_state['failed']:
                                    _dw_outcome = 'failed'
                                    break
                                if _dw_state['complete']:
                                    _dw_outcome = 'complete'
                                    break
                                if _pending_feedback:
                                    _dw_outcome = 'feedback'
                                    break
                                if cancel_event is not None and cancel_event.is_set():
                                    break
                                if not _dw_relay.has_viewer(conversation_id):
                                    break
                                # Handed off while waiting: the turn ends here
                                # and the model is not resumed in a conversation
                                # the user has left.  What is applied from now
                                # on is reported to the continuation.
                                if _apply_ledger.handed_off_to(conversation_id):
                                    _dw_end = 'handed_off'
                                    break
                                # Keeps the SSE connection observably alive so a
                                # closed browser tab tears the generator down.
                                if time.time() - _dw_beat > 15:
                                    _dw_beat = time.time()
                                    yield {'type': 'heartbeat', 'heartbeat': True}
                                await asyncio.sleep(0.5)
                            logger.info("⧗ DIFF_WAIT: ended (%s)", _dw_outcome or _dw_end)
                            yield {'type': 'diff_wait', 'state': 'done',
                                   'outcome': _dw_outcome or _dw_end,
                                   'segment_id': _dw_segment, **_dw_chip}
                            if _dw_outcome:
                                # Handed to the model below (or with the feedback that
                                # ended the wait); the next turn must not repeat them.
                                _apply_ledger.mark_state_reported(conversation_id, _dw_state)
                            if _dw_outcome in ('complete', 'failed'):
                                # The response is usually already the last
                                # message (appended on the way here); a second
                                # copy would replay it twice.
                                if assistant_text.strip() and not (
                                        conversation and conversation[-1].get('role') == 'assistant'):
                                    conversation.append({"role": "assistant", "content": assistant_text})
                                conversation.append({
                                    "role": "user",
                                    "content": _apply_ledger.format_report(_dw_state, _dw_outcome),
                                })
                                _dw_conv_start = len(conversation)
                                _dw_since = _apply_ledger.current_seq()
                                _dw_bounds = []
                                yield track_yield({
                                    'type': 'text',
                                    'content': ("\n\n**✅ All diffs applied — continuing.**\n\n"
                                                if _dw_outcome == 'complete' else
                                                "\n\n**⚠️ An apply did not succeed cleanly — reporting it.**\n\n"),
                                })
                                # The notice is text, which the client takes as
                                # the model streaming (state -> idle); restore
                                # the waiting-for-model spinner for the resume.
                                yield {
                                    'type': 'processing_state',
                                    'state': 'awaiting_model_response',
                                    'iteration': iteration + 1,
                                }
                                continue
                            if _dw_outcome == 'feedback':
                                _dw_note = _apply_ledger.format_report(_dw_state, 'feedback')
                    # Check for pending feedback without blocking.
                    # The feedback monitor runs continuously so any messages
                    # already received are in _pending_feedback right now.
                    # Yield to event loop first so the monitor can deposit
                    # items that are in the asyncio Queue but haven't been
                    # transferred to _pending_feedback yet.
                    await asyncio.sleep(0)
                    _pre_end_items = [
                        fb for fb in _drain_pending_feedback()
                        if fb['type'] == 'feedback'
                    ]

                    # Second-chance drain: if feedback was in-flight (e.g. the
                    # monitor was mid-await when we yielded above, or the
                    # WebSocket→queue→monitor round trip is delayed by event-
                    # loop contention or memory pressure), poll for up to the
                    # configured grace window before committing to a break
                    # decision — a single fixed short sleep silently stranded
                    # feedback that arrived a beat late (see ASR: feedback
                    # loss investigation).
                    if not _pre_end_items:
                        _pre_end_items = [
                            fb for fb in await _poll_for_feedback(self._FEEDBACK_GRACE_SECONDS)
                            if fb['type'] == 'feedback'
                        ]
                    pending_feedback_before_end = [fb.get('message', '') for fb in _pre_end_items]
                    
                    # If we found pending feedback, deliver it before ending
                    if pending_feedback_before_end:
                        combined_feedback = ' '.join(pending_feedback_before_end)
                        logger.info(f"🔄 PRE-END FEEDBACK: Processing {len(pending_feedback_before_end)} feedback message(s) before stream end")
                        
                        # The model just produced assistant_text in this iteration.
                        # We must add it to the conversation BEFORE the feedback
                        # so the model knows what it said and can respond to the
                        # feedback in context.  Without this, two consecutive user
                        # messages appear and the model loses its own output.
                        # It is usually already the last message (appended when
                        # the iteration ended); a second copy replays the
                        # response twice and doubles the diff-apply hold's count.
                        if assistant_text.strip() and not (
                                conversation and conversation[-1].get('role') == 'assistant'):
                            conversation.append({"role": "assistant", "content": assistant_text})

                        # Add feedback to conversation
                        conversation.append({
                            "role": "user",
                            # A diff-apply wait ended by this message hands the
                            # model what was applied before the user replied.
                            "content": ((_dw_note + "\n\n") if _dw_note else "")
                                       + f"[User feedback]: {combined_feedback}"
                        })
                        _dw_note = None
                        _dw_bounds.append(len(conversation))
                        
                        # Notify user
                        yield track_yield({
                            'type': 'text',
                            'content': f"\n\n**📝 Feedback received:** {combined_feedback}\n\n",
                            'timestamp': f"{int((time.time() - iteration_start_time) * 1000)}ms"
                        })
                        yield track_yield({
                            'type': 'feedback_delivered',
                            'message': combined_feedback[:80],
                            'feedback_ids': delivered_feedback_ids(_pre_end_items),
                        })
                        # Same as the diff-wait resume: the feedback notice
                        # cleared the spinner; the model call is next.
                        yield {
                            'type': 'processing_state',
                            'state': 'awaiting_model_response',
                            'iteration': iteration + 1,
                        }
                        
                        # Continue to next iteration so model can respond
                        logger.debug(f"🔄 PRE-END FEEDBACK: Continuing to next iteration to process feedback")
                        continue
                    
                    # Check if too many tools were blocked (indicates runaway loop)
                    if blocked_tools_this_iteration >= 3:
                        logger.warning(f"🔍 RUNAWAY_LOOP_DETECTED: {blocked_tools_this_iteration} tools blocked in iteration {iteration}, ending stream")
                        yield {'type': 'stream_end'}
                        break
                    # No tools executed - check if we should end the stream
                    if assistant_text.strip():
                        # Delegate the text-present continue-vs-end decision to
                        # the pure _decide_no_tool_outcome decider (characterized
                        # by tests/test_decide_no_tool_outcome.py). The caller
                        # owns all side effects below based on the verdict.
                        supports_prefill = self.model_config.get('supports_assistant_prefill', True)
                        # The incremental tracker's in_block is built from
                        # chunk boundaries, out-of-band flushes and a
                        # partial-line rewind, and has reported an open
                        # fence on complete responses more than once
                        # (2026-10-17 viz-flush seam; 2026-10-19 a closed
                        # mermaid block reported open with transitions=1 on
                        # claude).  The decision below is about the COMPLETE
                        # text, so take the verdict from a single pass over
                        # it and log the divergence with the incremental
                        # state so the next case is attributable.
                        _incr_open = bool(code_block_tracker.get('in_block'))
                        _full_open = self._fence_open_in_full_text(assistant_text)
                        if _incr_open != _full_open:
                            _fence_lines = [
                                (_ln, _l.rstrip()[:40])
                                for _ln, _l in enumerate(assistant_text.split('\n'), 1)
                                if _l.lstrip(' \t').startswith('`' * 3)
                            ]
                            logger.warning(
                                "🔍 FENCE_STATE_DIVERGENCE: incremental tracker in_block=%s "
                                "but a single pass over the complete text says %s; using "
                                "the full-text verdict. tracker=%r fence_lines=%r",
                                _incr_open, _full_open,
                                {k: v for k, v in code_block_tracker.items()
                                 if k != 'accumulated_content'},
                                _fence_lines,
                            )
                        _verdict, _reason, _probe = self._decide_no_tool_outcome(
                            assistant_text=assistant_text,
                            supports_prefill=supports_prefill,
                            tools_executed=tools_executed_this_iteration,
                            last_stop_reason=last_stop_reason,
                            iteration=iteration,
                            max_iterations=max_iterations,
                            continuation_happened=continuation_happened,
                            code_block_open=_full_open,
                            blocked_tools=blocked_tools_this_iteration,
                            prev_is_tool_result=False,
                            textonly_grace_used=textonly_grace_used,
                            empty_completion_retry_used=empty_completion_retry_used,
                            block_continue_stalls=block_continue_stalls,
                            intent_stalls=intent_stalls,
                            repetition_stopped=self._repetition_suppressed,
                        )
                        if _probe:
                            _grace_probe(_probe[0], says_continue=_probe[1], decider=_probe[2])

                        if _verdict == 'judge_intent':
                            # The decider's phrase prefilter matched on a clean,
                            # tool-free, non-question turn end. Substring matching
                            # cannot distinguish a genuine dangling announcement
                            # from an intent phrase inside quoted/drafted content,
                            # a conditional-on-the-user future, negation, or past
                            # tense — so resolve with a cheap-tier judge call on
                            # the response tail. Fail-closed: judge error or "no"
                            # ends the turn (a wrong "end" costs one lost
                            # auto-continue; a wrong "continue" costs a
                            # full-context primary-model round trip).
                            from app.services.intent_judge import judge_dangling_intent
                            _judge_yes = await judge_dangling_intent(assistant_text)
                            _grace_probe('NO_PREFILL_INTENT',
                                         says_continue=_judge_yes, decider='judge')
                            logger.info(
                                f"⚖️ INTENT_JUDGE: prefilter matched, judge says "
                                f"{'continue' if _judge_yes else 'end'} (iteration={iteration})"
                            )
                            if _judge_yes:
                                _verdict, _reason = 'inject_intent_continue', 'no_prefill_intent_continue'
                            else:
                                _verdict, _reason = 'end', 'no_prefill_end'

                        if _verdict == 'judge_offer':
                            # Fail-closed like the intent judge: error or "no"
                            # ends the turn, so an offer to post, commit or
                            # apply something is never acted on unapproved.
                            _offer_yes = await judge_research_offer(assistant_text)
                            logger.info(
                                f"⚖️ RESEARCH_OFFER_JUDGE: prefilter matched, judge says "
                                f"{'continue' if _offer_yes else 'end'} (iteration={iteration})"
                            )
                            if _offer_yes:
                                _verdict, _reason = 'inject_intent_continue', 'no_prefill_offer_continue'
                            else:
                                _verdict, _reason = 'end', 'no_prefill_end'

                        # The iteration-end block above ("Add assistant response
                        # to conversation") has already appended this turn's
                        # text whenever assistant_text is non-empty, which is
                        # a precondition of every inject branch below.  A second
                        # append was being merged by the pre-send coalesce into
                        # one assistant turn holding the text twice.
                        _assistant_turn_pending = (
                            not conversation or conversation[-1].get('role') != 'assistant')
                        if _verdict == 'inject_max_tokens':
                            logger.info(
                                f"🔄 MAX_TOKENS_CONTINUE: Model hit max_tokens on non-prefill model, "
                                f"injecting continuation prompt (iteration {iteration})"
                            )
                            if _assistant_turn_pending:
                                conversation.append({"role": "assistant", "content": assistant_text})
                            conversation.append({
                                "role": "user",
                                "content": "[System: Your previous response was cut off due to length limits. Continue exactly where you left off.]"
                            })
                            continue
                        if _verdict == 'inject_intent_continue':
                            # Reset-on-progress: if tools ran since the last
                            # intent-continue, this is genuine intent→work→intent
                            # (reset the stall counter); otherwise it's a
                            # consecutive no-progress intent (count it toward the
                            # cap). Clear the progress flag for the next round.
                            if tools_since_intent_continue:
                                intent_stalls = 0
                            else:
                                intent_stalls += 1
                            tools_since_intent_continue = False
                            logger.info(
                                f"🔄 NO_PREFILL_INTENT_CONTINUE: non-prefill model announced "
                                f"intent on clean stop; injecting follow-through prompt "
                                f"(iteration={iteration}, intent_stalls={intent_stalls}/"
                                f"{self._INTENT_CONTINUE_STALL_CAP})"
                            )
                            if _assistant_turn_pending:
                                conversation.append({"role": "assistant", "content": assistant_text})
                            conversation.append({
                                "role": "user",
                                "content": (
                                    RESEARCH_OFFER_CONTINUE_NOTE
                                    if _reason == 'no_prefill_offer_continue' else
                                    "[System: You described an action you intend to take but have not taken it yet. Proceed now — either call the tool you described, or if no action is actually needed, give your final answer.]"
                                ),
                            })
                            continue
                        if _verdict == 'block_continue':
                            # Non-prefill model cut off mid-code-block on a clean
                            # stop. Reset the stall counter on PROGRESS (new fence
                            # transitions since the last block_continue round, OR
                            # a large round) so genuine multi-round completion is
                            # unbounded; otherwise count it as a stall. The decider
                            # already enforced the cap, so reaching here means we
                            # continue this round.
                            _now_transitions = code_block_tracker.get('fence_transitions', 0)
                            _made_progress = (
                                _now_transitions > prev_fence_transitions
                                or len(assistant_text) >= _BLOCK_CONTINUE_BIG_OUTPUT
                            )
                            if _made_progress:
                                block_continue_stalls = 0
                            else:
                                block_continue_stalls += 1
                            prev_fence_transitions = _now_transitions
                            logger.info(
                                f"🔄 NO_PREFILL_BLOCK_CONTINUE: open fence on clean stop; "
                                f"injecting block-completion prompt (iteration={iteration}, "
                                f"progress={_made_progress}, stalls={block_continue_stalls}/"
                                f"{self._BLOCK_CONTINUE_STALL_CAP}, transitions={_now_transitions})"
                            )
                            if _assistant_turn_pending:
                                conversation.append({"role": "assistant", "content": assistant_text})
                            conversation.append({
                                "role": "user",
                                "content": "[System: Your previous response was cut off in the middle of a code block. Continue exactly where you left off and finish the code block — do not restart it.]"
                            })
                            continue
                        if _verdict == 'spend_textonly_continue':
                            textonly_grace_used += 1
                            logger.info(
                                f"🔄 {_reason.upper()}: granting continuation "
                                f"(iteration={iteration}, grace={textonly_grace_used})"
                            )
                            continue
                        if _verdict == 'continue':
                            logger.debug(f"🔍 CONTINUE: {_reason} (iteration={iteration})")
                            continue
                        # _verdict == 'end'
                        # Research rigor (design/research-modes.md): at deep and
                        # exhaustive a judge lists the answer's open items, and
                        # the turn continues while one the tools could settle
                        # remains.  Returns 'end' at once, with no model call,
                        # when the turn has no research mode.
                        _gate = await research_gate_at_turn_end(
                            getattr(self, 'research_mode', None), _research_gate_state,
                            reason=_reason, answer=assistant_text, messages=messages,
                            conversation_id=conversation_id, iteration=iteration,
                            max_iterations=max_iterations)
                        if _gate.notice:
                            yield track_yield({'type': 'text', 'content': _gate.notice})
                        if _gate.action == 'continue':
                            if _assistant_turn_pending:
                                conversation.append({"role": "assistant", "content": assistant_text})
                            conversation.append({"role": "user", "content": _gate.note})
                            yield {
                                'type': 'processing_state',
                                'state': 'awaiting_model_response',
                                'iteration': iteration + 1,
                            }
                            continue
                        if _reason == 'repetition_stopped':
                            from app.utils.repetition_guard import REPETITION_NOTICE
                            logger.info(
                                f"✂️ STREAM_REPETITION: turn ended after loop "
                                f"(iteration={iteration}, stop_reason={last_stop_reason})"
                            )
                            yield track_yield({'type': 'text', 'content': REPETITION_NOTICE})
                        elif _reason == 'no_prefill_end':
                            logger.info(
                                f"🛑 NO_PREFILL_END: Model doesn't support prefill, ending stream "
                                f"after text-only response (continuation={continuation_happened}, "
                                f"stop_reason={last_stop_reason})"
                            )
                        elif _reason == 'stream_end':
                            logger.info(
                                f"\n📊 Final stream metrics: "
                                f"events={stream_metrics['events_sent']}, "
                                f"bytes={stream_metrics['bytes_sent']}, "
                                f"avg_size={stream_metrics['bytes_sent']/max(stream_metrics['events_sent'],1):.2f}, "
                                f"min={min(stream_metrics['chunk_sizes']) if stream_metrics['chunk_sizes'] else 0}, "
                                f"max={max(stream_metrics['chunk_sizes']) if stream_metrics['chunk_sizes'] else 0}, "
                                f"duration={time.time()-stream_metrics['start_time']:.2f}s\n"
                            )
                        else:
                            logger.debug(f"🔍 STREAM_END ({_reason}): ending stream (iteration={iteration})")
                        yield {'type': 'stream_end'}
                        break
                    else:
                        # No text, no tools. Route through the SAME pure decider
                        # used by the text branch above — it owns the iteration
                        # safety cap, the Option A empty-after-tools nudge, and
                        # the empty-completion retry. The caller performs the
                        # side effects per returned verdict. (iteration>=100 is
                        # folded in: the decider returns ('end','max_iterations').)
                        _prev_is_tool_result = (
                            len(conversation) >= 1 and
                            isinstance(conversation[-1].get('content'), list) and
                            any(
                                b.get('type') == 'tool_result'
                                for b in conversation[-1]['content']
                                if isinstance(b, dict)
                            )
                        )
                        _verdict, _reason, _probe = self._decide_no_tool_outcome(
                            assistant_text=assistant_text,
                            supports_prefill=self.model_config.get('supports_assistant_prefill', True),
                            tools_executed=tools_executed_this_iteration,
                            last_stop_reason=last_stop_reason,
                            iteration=iteration,
                            max_iterations=max_iterations,
                            continuation_happened=continuation_happened,
                            code_block_open=bool(code_block_tracker.get('in_block')),
                            blocked_tools=blocked_tools_this_iteration,
                            prev_is_tool_result=_prev_is_tool_result,
                            textonly_grace_used=textonly_grace_used,
                            empty_completion_retry_used=empty_completion_retry_used,
                            output_tokens=iteration_usage.output_tokens or 0,
                            max_output_tokens=int(provider_config.max_output_tokens or 0),
                            oversized_output_used=oversized_output_used,
                        )
                        if _probe:
                            _grace_probe(_probe[0], says_continue=_probe[1], decider=_probe[2])

                        if _verdict == 'nudge':
                            textonly_grace_used += 1
                            _empty_cap = 3 if last_stop_reason in ('max_tokens', 'length') else 1
                            logger.info(
                                f"🔄 EMPTY_AFTER_TOOLS_RETRY: Model returned nothing after tool results "
                                f"(iteration={iteration}, grace={textonly_grace_used}/{_empty_cap}, "
                                f"stop_reason={last_stop_reason!r}). Nudging."
                            )
                            # Append the nudge as a text block INSIDE the existing
                            # tool_result user turn, not as a new user message.
                            # A separate user turn after user[tool_result] yields
                            # two consecutive same-role messages (see the
                            # MSG_STRUCT same_role_adjacent_idx diagnostic), which
                            # opus4.8 answers with another empty completion —
                            # turning this recovery nudge into the cause of the
                            # empty-response loop it is trying to break.
                            conversation[-1]["content"].append({
                                "type": "text",
                                "text": (
                                    "[System: You did not provide an answer after a series of tool "
                                    "calls, which usually indicates you did not synthesize an answer "
                                    "from the tool results above. Would you like to continue with "
                                    "additional tool calls, or present a summary of your findings to "
                                    "the user?]"
                                ),
                            })
                            continue
                        if _verdict == 'spend_empty_retry':
                            # Transient empty completion after a normal user
                            # message — a bare retry re-issues the identical
                            # request without creating two consecutive user turns.
                            empty_completion_retry_used += 1
                            _what = ("Stream closed with no terminal event"
                                     if _reason == 'dropped_stream_retry'
                                     else "Model returned nothing after a normal user message")
                            logger.info(
                                f"🔄 EMPTY_COMPLETION_RETRY ({_reason}): {_what} "
                                f"(iteration={iteration}, "
                                f"retry={empty_completion_retry_used}/2, "
                                f"stop_reason={last_stop_reason!r}). Re-issuing request."
                            )
                            continue
                        if _verdict == 'correct_oversized_output':
                            oversized_output_used += 1
                            logger.warning(
                                f"✂️ OVERSIZED_OUTPUT: output cap hit with nothing delivered "
                                f"(iteration={iteration}, out_tok={iteration_usage.output_tokens}, "
                                f"max_tokens={provider_config.max_output_tokens}, "
                                f"stop_reason={last_stop_reason!r}). Asking the model to split the work."
                            )
                            self._append_to_last_user_turn(
                                conversation,
                                self._oversized_output_note(provider_config.max_output_tokens),
                            )
                            continue
                        if _reason == 'refusal':
                            # Refusal recovery ladder. A refusal is
                            # deterministic for a given payload, so a bare
                            # retry is useless — but the verdict is measured
                            # to be strongly payload-SIZE dependent: the same
                            # conversation that refuses with ~77k chars of
                            # injected file context passes without it, and a
                            # benign system prompt of equal size refuses
                            # identically. Each rung retries ONCE with a
                            # legitimately reduced payload. Content is never
                            # perturbed or obfuscated to evade the
                            # classifier: we only send less.
                            #
                            # Only for refusals that size can change: no
                            # category (the original case) or
                            # reasoning_extraction.  Any other category
                            # (cyber, ...) is not retried at all.
                            from app.utils.refusal_details import refusal_is_recoverable
                            _recoverable = refusal_is_recoverable(last_stop_category)
                            # What the user is shown if this pass ends the turn:
                            # where the refusal landed, what was sent, what it
                            # costs and what can be done (the request is still
                            # as sent here; a rung below changes it and retries).
                            _refusal_err = self._refusal_chunk(
                                category=last_stop_category,
                                explanation=last_stop_explanation,
                                iteration=iteration, started_at=iteration_start_time,
                                first_content_at=_first_content_at,
                                thinking_seen=bool(_td_state.native_thinking_seen
                                                   or completed_thinking_blocks),
                                text_chars=0, tool_calls=len(active_tools),
                                usage=iteration_usage, system_content=system_content,
                                conversation=conversation,
                                tool_count=len(bedrock_tools or []),
                                retries=refusal_retries_sent,
                            )
                            if not _recoverable:
                                logger.warning(
                                    "🚫 REFUSAL: provider declined this request "
                                    "(model=%s, iteration=%s, category=%s). Not "
                                    "retrying: category is not size-dependent.",
                                    self.model_id, iteration, last_stop_category,
                                )
                                yield _refusal_err
                                yield {'type': 'stream_end'}
                                break
                            _cb_marker = 'Below is the current codebase of the user:'
                            if (refusal_rungs_used == 0
                                    and isinstance(system_content, str)
                                    and _cb_marker in system_content):
                                refusal_rungs_used = 1
                                _head, _tail = system_content.split(_cb_marker, 1)
                                system_content = (
                                    _head + _cb_marker +
                                    "\n\n(File context omitted for this request: "
                                    "the model declined the full-size payload. "
                                    "Do NOT guess at file contents — ask the "
                                    "user to re-attach specific files if "
                                    "needed.)"
                                )
                                # The echoed thinking blocks are signed against
                                # the system prompt just replaced; left in, the
                                # retry 400s on signature before the smaller
                                # payload is evaluated.
                                _nt = self._strip_thinking_blocks(conversation)
                                logger.warning(
                                    "🪜 REFUSAL_RECOVERY rung 1: dropped %d chars "
                                    "of injected file context and %d echoed "
                                    "thinking block(s), retrying (category=%s).",
                                    len(_tail), _nt, last_stop_category,
                                )
                                yield {'type': 'refusal_recovery', 'rung': 1,
                                       'message': (
                                           'The model declined this request; '
                                           'retrying without injected file '
                                           'context.')}
                                refusal_retries_sent += 1
                                continue
                            if refusal_rungs_used <= 1:
                                refusal_rungs_used = 2
                                # Compaction edits the message prefix the blocks
                                # are bound to: the same failure as rung 1.
                                _nt = self._strip_thinking_blocks(conversation)
                                _n = self._compact_older_assistant_turns(conversation)
                                if _n:
                                    logger.warning(
                                        "🪜 REFUSAL_RECOVERY rung 2: compacted "
                                        "%d older assistant turns and dropped %d "
                                        "echoed thinking block(s), retrying "
                                        "(category=%s).", _n, _nt, last_stop_category,
                                    )
                                    yield {'type': 'refusal_recovery', 'rung': 2,
                                           'message': (
                                               'The model declined again; '
                                               'retrying with older history '
                                               'compacted.')}
                                    refusal_retries_sent += 1
                                    continue
                            # Ladder exhausted (or nothing left to reduce).
                            logger.warning(
                                "🚫 REFUSAL: provider declined this request "
                                "(model=%s, iteration=%s, category=%s, input_tokens=%s, "
                                "recovery_rungs_tried=%s). Ending turn.",
                                self.model_id, iteration, last_stop_category,
                                getattr(iteration_usage, 'input_tokens', '?'),
                                refusal_rungs_used,
                            )
                            yield _refusal_err
                            yield {'type': 'stream_end'}
                            break
                        # _verdict == 'end' (no_activity or max_iterations)
                        if _reason == 'oversized_output':
                            logger.warning(
                                f"✂️ OVERSIZED_OUTPUT: cap hit again with nothing delivered "
                                f"(iteration={iteration}, max_tokens={provider_config.max_output_tokens}). "
                                f"Ending turn."
                            )
                            yield {'type': 'error', 'content': (
                                f'The model reached its output limit '
                                f'({provider_config.max_output_tokens} tokens) twice in a '
                                f'row without delivering any text or a complete tool '
                                f'call, so this turn was stopped. '
                                + self._max_tokens_source_hint(
                                    getattr(self, '_max_tokens_source', None))
                            )}
                        if _reason == 'max_iterations':
                            logger.debug(f"🔍 MAX_ITERATIONS: Reached maximum iterations ({iteration}), ending stream")
                        else:
                            logger.debug(f"🔍 NO_ACTIVITY: No tools or text in iteration {iteration}, ending stream")
                        # Carry the exit reason.  Both verdicts here mean the
                        # model stopped WITHOUT delivering a closing turn:
                        # 'no_activity' is an empty completion that outlived the
                        # nudge/retry budget, 'max_iterations' is a budget cut.
                        # A bare stream_end is indistinguishable from a normal
                        # completion, which is how a Task Card block recorded a
                        # transcript stopping at a tool call as a SUCCESS and
                        # fed it downstream.  Additive key only; consumers that
                        # ignore it are unaffected.
                        yield {'type': 'stream_end', 'reason': _reason}
                        break
                
                # Clean up iteration resources to prevent memory leaks
                self._cleanup_iteration_resources()

            except Exception as e:  # Intentionally broad: delegates to _classify_and_handle_error()
                # which triages throttling, auth, transient, read-timeout, and generic errors
                error_str = str(e)
                # One line per failure.  The traceback goes to debug here and
                # to error below, once the failure is known not to be retried:
                # a read timeout retried five times printed five full urllib3
                # stacks and nothing that said what was wrong.
                logger.warning(f"Error in stream_with_tools iteration {iteration}: {error_str}")
                logger.debug(f"stream_with_tools iteration {iteration} traceback", exc_info=e)
                
                # A "prompt is too long" / context-limit rejection is raised
                # synchronously by the provider client BEFORE any streaming
                # begins, so no UsageEvent ever reaches _handle_usage_event
                # and record_iteration() never fires for this attempt — the
                # exact gap that left the debug panel empty for a retry that
                # failed on token count while working fine for an ordinary
                # successful turn. record_failure() is the dedicated,
                # always-persisting fallback for precisely this case.
                if conversation_id and (
                    "prompt is too long" in error_str
                    or "Input is too long" in error_str
                    or "exceed context limit" in error_str
                ):
                    try:
                        from app.utils.context_debug import record_failure
                        _base_limit = self.model_config.get('token_limit', 200000) if self.model_config else 200000
                        _eff_limit = (
                            self.model_config.get('extended_context_limit', _base_limit)
                            if self.model_config and self.model_config.get('supports_extended_context')
                            else _base_limit
                        )
                        record_failure(
                            conversation_id, iteration,
                            error_message=error_str,
                            system_content=system_content,
                            conversation=conversation,
                            effective_limit=_eff_limit,
                        )
                    except Exception as _dbg_e:  # noqa: BLE001 - diagnostics must never break error handling
                        logger.debug(f"context_debug.record_failure call failed (non-fatal): {_dbg_e}")
                    # Providers that raise instead of yielding an ErrorEvent
                    # land here; same record as the ErrorEvent branch.
                    self._record_overflow_pressure(conversation_id, error_str)
                    # And the same in-place recovery: fold (or, on a
                    # person's turn, shed), then send again.
                    from app.utils import overflow_resend
                    _recovered = await overflow_resend.recover_async(
                        conversation_id, conversation, iteration, error_str,
                        system_content=system_content,
                        background=self._background_turn,
                        all_tools=all_tools, tools=bedrock_tools,
                        project_root=project_root,
                        allow_tool_move=not tool_allowlist)
                    if _recovered:
                        if _recovered.get('retool'):
                            # Unused tools were moved within reach.
                            (all_tools, bedrock_tools, builtin_tool_names,
                             internal_tool_names, optional_only_tools) = await self._load_and_prepare_tools(
                                extra_tools, tool_allowlist=tool_allowlist,
                                messages=messages, project_root=project_root,
                                conversation_id=conversation_id,
                                tool_denylist=tool_denylist,
                                unattended=unattended,
                            )
                        yield track_yield({'type': 'text', 'content': _recovered['line']})
                        self._cleanup_iteration_resources()
                        continue

                # Classify error and determine handling strategy
                error_info = self._classify_and_handle_error(
                    e, error_str, iteration, tool_results,
                    throttle_state, inter_tool_delay,
                    iteration_usages, provider_config
                )
                # A Bedrock read timeout while the credential has expired
                # looks exactly like a slow endpoint.  Ask before retrying.
                if error_info['type'] == 'read_timeout':
                    _auth_help = await self._credential_failure_behind_timeout(iteration)
                    if _auth_help:
                        from app.utils.infra_errors import authorization_denial
                        _probe_denial = authorization_denial(_auth_help)
                        error_info = (
                            self._authz_error_info(_probe_denial, error_str, message=_auth_help)
                            if _probe_denial else self._auth_error_info(_auth_help, error_str))
                if error_info['type'] == 'generic':
                    logger.error(f"Unrecoverable error in stream_with_tools iteration "
                                 f"{iteration}: {error_str}", exc_info=e)
                elif not error_info['should_retry']:
                    logger.error(f"{error_info['type']} error in stream_with_tools iteration "
                                 f"{iteration}, not retried: {error_str}")
                
                # 'throttling' is retried only for the conversation that has
                # priority (see _classify_and_handle_error).
                if (error_info['type'] in ('read_timeout', 'transient', 'throttling')
                        and error_info['should_retry']):
                    logger.warning(f"🔄 {error_info['type'].upper()}_RETRY: "
                                  f"Attempt {throttle_state['retry_count']}/{throttle_state['max_retries']}, "
                                  f"waiting {error_info['delay']}s before retry")
                    
                    yield {
                        'type': 'heartbeat', 'heartbeat': True,
                        'timestamp': f"{int((time.time() - iteration_start_time) * 1000)}ms"
                    }
                    
                    # Said for the first attempts only: a connection episode
                    # can run to dozens, and each line stays in the answer.
                    if (assistant_text.strip()
                            and throttle_state['retry_count'] <= throttle_state['max_retries']):
                        label = {'transient': 'Service temporarily unavailable',
                                 'throttling': 'Rate limited'}.get(
                                     error_info['type'], 'Connection timed out')
                        yield {
                            'type': 'text',
                            'content': f'\n\n⏳ *{label}, retrying...*\n\n',
                            'timestamp': f"{int((time.time() - iteration_start_time) * 1000)}ms"
                        }
                    
                    await asyncio.sleep(error_info['delay'])
                    self._cleanup_iteration_resources()
                    continue  # Retry same iteration
                
                # Non-retryable: yield error chunk and return
                from app.utils.context_debug import is_context_overflow_error
                # A person's turn that lost its credential after doing work
                # waits for it and repeats this model call.
                if error_info['type'] == 'auth' and self._auth_wait_applies(
                        conversation_id, iteration, unattended=unattended,
                        is_delegate=is_delegate, throttle_state=throttle_state):
                    _auth_resumed = False
                    async for _aev in self._hold_for_credentials(
                            iteration, throttle_state,
                            lambda: bool(_pending_feedback) or (
                                cancel_event is not None and cancel_event.is_set())):
                        if _aev.get('type') == self._AUTH_WAIT_DECISION:
                            _auth_resumed = _aev['resume']
                        else:
                            yield _aev
                    if _auth_resumed:
                        self._cleanup_iteration_resources()
                        continue  # Repeat the same iteration
                if is_context_overflow_error(error_str) and self._background_turn:
                    # Tagged for the client (see the ErrorEvent branch above).
                    from app.utils.provider_error_chunks import build_context_limit_chunk
                    yield build_context_limit_chunk(error_str)
                    return
                if is_context_overflow_error(error_str):
                    from app.utils import overflow_collect
                    _ov_chunk = overflow_collect.error_chunk(
                        conversation_id, conversation, system_content,
                        iteration, error_str, project_root=project_root,
                        all_tools=all_tools, tools=bedrock_tools)
                    if _ov_chunk:
                        yield _ov_chunk
                        return
                yield error_info['error_chunk']
                if error_info['type'] == 'auth':
                    logger.info(f"🔐 AUTH_ERROR: Yielded authentication error chunk")
                return
        # Stop the feedback monitor
        if _feedback_monitor_task and not _feedback_monitor_task.done():
            _feedback_monitor_task.cancel()

        # Final straggler drain: feedback can land in _pending_feedback during
        # turn teardown — after the last in-loop drain/pre-end poll returned but
        # before the loop broke — where no remaining code path delivers it. The
        # monitor still acks it as 'queued' (giving the user a false "awaiting
        # model" signal), then this generator's finally reclaims the shared list
        # (refcount → 0) and the item vanishes with no trace (see ASR: feedback
        # loss investigation). Cancel the monitor FIRST (no await between cancel
        # and drain, so it cannot re-populate the list), then re-enqueue any
        # straggler onto the conversation's surviving feedback queue so the next
        # turn's monitor re-captures and delivers it rather than losing it.
        if conversation_id:
            _leftover = _drain_pending_feedback()
            # Recover feedback that was STAGED but never injected.  A tool
            # boundary drain POPS an item out of the shared pending list into
            # deferred_feedback_messages, and the sole injection point is the
            # end-of-iteration append.  A turn that ends between those two
            # points discarded it silently — the drain above cannot see it,
            # because it is no longer in the shared list.  Three real paths do
            # exactly that: the mid-stream-continuation break, the
            # non-retryable-provider-error break, and any exception unwinding
            # the iteration.  The user had already been shown a
            # 'feedback_delivered' ack by then, so the loss was silent AND
            # actively misreported.
            try:
                _staged = list(deferred_feedback_messages)
            except NameError:
                _staged = []  # loop body never ran; nothing could be staged
            if _staged:
                deferred_feedback_messages.clear()
                deferred_feedback_items.clear()
                logger.warning(
                    f"🔄 FEEDBACK_STAGED_RECOVERY: {len(_staged)} feedback "
                    f"item(s) were staged at a tool boundary but the turn ended "
                    f"before injection for {conversation_id}; recovering."
                )
                _leftover.extend(
                    {'type': 'feedback', 'message': _m} for _m in _staged
                )
            if _leftover:
                # An 'interrupt' straggler is moot here: the turn it would have
                # interrupted is already over.
                _msgs = [
                    _m for _m in (
                        _i.get('message', '') for _i in _leftover
                        if _i.get('type') == 'feedback'
                    ) if _m.strip()
                ]
                if _msgs:
                    logger.warning(
                        f"🔄 FEEDBACK_STRAGGLER: {len(_msgs)} feedback item(s) "
                        f"captured during turn teardown for {conversation_id}; "
                        f"the browser's FeedbackRecoveryWatcher resubmits its "
                        f"retained copy as a new turn."
                    )
                # These used to be re-enqueued onto the conversation's feedback
                # queue "for the next turn".  Nothing drains that queue until a
                # new turn starts, so the text sat there indefinitely while the
                # user was shown a "deferred to next turn" chip for feedback
                # that was never going to arrive.  Emitting a chunk here does
                # not help either: the SSE relay has already broken on
                # stream_end.  The browser owns the recovery (FeedbackRecoveryWatcher,
                # from the feedbackRetention store), and a re-enqueued
                # copy would now be injected a SECOND time if another turn did
                # start, so the item is deliberately dropped here.
        
        # ------------------------------------------------------------------
        # Autocompaction hook: if this conversation is a delegate, compress
        # the full conversation into a MemoryCrystal.  The crystal is yielded
        # as a 'crystal_ready' event so the caller (DelegateManager / server)
        # can store it and unblock downstream delegates.
        #
        # Only runs for delegate conversations (is_delegate=True).  Runs AFTER the stream is complete but BEFORE the usage report,
        # so the crystal tokens are included in the final accounting.
        # ------------------------------------------------------------------
        if is_delegate and conversation_id and conversation:
            try:
                from app.agents.compaction_engine import get_compaction_engine, MIN_COMPACTION_TOKENS
                engine = get_compaction_engine()
                # Convert conversation to simple dicts for the engine
                msgs_for_compaction = [
                    m if isinstance(m, dict) else {"role": getattr(m, "role", ""), "content": getattr(m, "content", "")}
                    for m in conversation
                ]
                crystal = await engine.compact(msgs_for_compaction, conversation_id, conversation_id)
                if crystal:
                    yield {'type': 'crystal_ready', 'crystal': crystal.model_dump(mode='json')}
                    logger.info(f"💎 Autocompaction complete for {conversation_id}")
            except (ImportError, RuntimeError, ValueError, OSError) as exc:
                logger.warning(f"💎 Autocompaction failed (non-fatal): {exc}")

        # FINAL REPORT: Log comprehensive usage summary
        if iteration_usages and conversation_id:
            logger.info("\n" + "=" * 80)
            logger.info(f"📊 FINAL USAGE REPORT - Conversation {conversation_id}")
            logger.info("=" * 80)
            logger.info(f"Total Iterations:        {len(iteration_usages)}")
            logger.info(f"Total Fresh Input:       {cumulative_usage.input_tokens:>12,} tokens")
            logger.info(f"Total Cached Input:      {cumulative_usage.cache_read_tokens:>12,} tokens (FREE)")
            logger.info(f"Total Cache Written:     {cumulative_usage.cache_write_tokens:>12,} tokens")
            logger.info(f"Total Output:            {cumulative_usage.output_tokens:>12,} tokens")
            
            total_billable = cumulative_usage.input_tokens + cumulative_usage.output_tokens
            total_potential = total_billable + cumulative_usage.cache_read_tokens
            
            if total_potential > 0:
                overall_savings = (cumulative_usage.cache_read_tokens / total_potential) * 100
                logger.info(f"Overall Cache Efficiency: {overall_savings:>11.1f}%")
                logger.info(f"Total Billable Tokens:   {total_billable:>12,}")
                logger.info(f"Tokens Saved by Cache:   {cumulative_usage.cache_read_tokens:>12,}")
            
            # Check if cache ever worked
            cache_ever_worked = any(u.cache_read_tokens > 0 for u in iteration_usages)
            if not cache_ever_worked and len(iteration_usages) > 1:
                logger.error("🚨 CACHE NEVER ACTIVATED ACROSS ALL ITERATIONS!")
                logger.error("   This conversation used ZERO cached tokens")
                logger.error("   Caching may be disabled or broken")
            
            # Check for throttling events
            throttle_events = [u for u in iteration_usages if getattr(u, 'was_throttled', False)]
            if throttle_events:
                logger.warning(f"⚠️  Throttled {len(throttle_events)} times during this conversation")
            
            logger.info("=" * 80 + "\n")

    def _has_unclosed_inline_code(self, text: str) -> bool:
        """True if ``text`` ends inside an unterminated inline-code span.

        The fence tracker only accounts for ``` ``` ```-delimited blocks;
        single-backtick inline spans are invisible to it. A CLEAN stop whose
        text ends mid-span (e.g. ``The bug is clear: `DirectoryBrowser``) is
        objective truncation — a finished answer virtually never ends inside
        an open inline span. This is the inline sibling of the open_fence
        evidence used by the NO_PREFILL_BLOCK continuation branch.

        Delegates to CommonMark-exact span pairing (a run of N backticks is
        closed only by the next run of exactly N).  The previous odd/even
        run count, after a lazy ``\\`\\`\\`.*?\\`\\`\\``` fence strip, mangled a
        4-backtick span holding three literal backticks and reported a
        completed answer as truncated -- see app/utils/inline_code_spans.py.
        """
        from app.utils.inline_code_spans import ends_inside_code_span
        return ends_inside_code_span(text)

    def _fence_open_in_full_text(self, text: str) -> bool:
        """Open-fence state of a COMPLETE response, derived in one pass.

        Same grammar as the streaming tracker (``_update_code_block_tracker``
        reads a whole string line by line, trailing partial line included),
        but with no chunk-boundary state to inherit.  Used where a decision
        is made about the finished text rather than the stream.
        """
        fresh: Dict[str, Any] = {'in_block': False, 'block_type': None,
                                 'fence_transitions': 0, 'fence_indent': 0,
                                 'accumulated_content': ''}
        if text:
            self._update_code_block_tracker(text, fresh)
        return bool(fresh.get('in_block'))

    def _update_code_block_tracker(self, text: str, tracker: Dict[str, Any]) -> None:
        """Update code block tracking state based on text content."""
        if not text:
            return

        # A chunk boundary can fall inside a line.  The content optimizer
        # splits on whitespace, so a diff context line " ```bash" reaches
        # this method as "\n " and then "```bash"; measured on its own, the
        # second fragment is a column-0 fence and the diff-body guard below
        # (indent > 0 is content) cannot see it.  Each call still reads its
        # trailing unterminated line at once -- single-call users depend on
        # that -- but records the line and the state it was read from; the
        # next call rewinds to that state and re-reads the whole line.  The
        # rewind is skipped when the state moved in between (an external
        # reset, e.g. the hallucination path, must win).
        _STATE_KEYS = ('in_block', 'block_type', 'backtick_count',
                       'fence_indent', 'accumulated_content',
                       'fence_transitions')

        def _snap():
            return {k: tracker[k] for k in _STATE_KEYS if k in tracker}

        _partial = tracker.pop('_partial_line', '')
        _before = tracker.pop('_partial_before', None)
        _after = tracker.pop('_partial_after', None)
        if _partial and _before is not None and _snap() == _after:
            for k in _STATE_KEYS:
                if k in _before:
                    tracker[k] = _before[k]
                else:
                    tracker.pop(k, None)
            text = _partial + text

        # Debug logging to track state changes
        was_in_block = tracker.get('in_block', False)
        was_block_type = tracker.get('block_type')
            
        # Plausible language-tag pattern.  Real language identifiers are
        # short, start with a letter, and contain only word-class chars
        # plus a small set of separators (``c++``, ``vega-lite``, ``c#``).
        # Prose fragments like ``Acknowledged. I won't fabricate...`` end
        # up here when the tracker miscounts backticks inside narrative
        # text and have previously been interpolated verbatim into the
        # continuation prompt — see the recursive-loop incident.  Anything
        # not matching this is treated as an untyped fence (``block_type``
        # = None), which the continuation path already handles via the
        # ``block_type or 'code'`` fallback.
        from app.text_delta_processor import (
            _FENCE_BEARING_BLOCK_TYPES,
            _MODIFIER_BEARING_BLOCK_TYPES,
            fence_base_lang,
        )
        _LANG_TAG_RE = re.compile(r'^[a-zA-Z][a-zA-Z0-9+#_\-]{0,30}$')
        lines = text.split('\n')
        # State just before the trailing unterminated line is read, kept so
        # the next call can rewind and re-read that line whole (see above).
        _tail_before = None
        for _idx, line in enumerate(lines):
            if _idx == len(lines) - 1 and line:
                _tail_before = _snap()
            # CommonMark allows at most 3 spaces of indent on a fence, and a
            # fence line inside a DIFF body always carries a '+'/'-'/' '
            # prefix. line.strip() erased that prefix, so a context line
            # holding a fence (' ```html-mockup' — routine when patching any
            # markdown or prompt file) was read as a real opener. Stripping
            # only the right side, and bounding the left indent, keeps the
            # prefix visible so such a line is correctly ignored.
            stripped = line.rstrip()
            _indent = len(stripped) - len(stripped.lstrip(' \t'))
            stripped = stripped.lstrip(' \t')
            if _indent > 3:
                continue  # over-indented: not a fence per CommonMark
            # A fence-bearing block opened at column 0 can only be acted on by
            # a column-0 fence; anything indented is its body content. This
            # must gate BOTH fence branches, not just the lang-tagged opener
            # below: the diff body's bare closer ('   ```') was reaching the
            # close branch and closing the diff early, after which the diff's
            # real column-0 closer had nothing to close and fell through to
            # the bare-opener branch — creating a PHANTOM open block that left
            # in_block=True at stream end. That fired the block_continue
            # continuation prompt against an already-complete response, on
            # every response containing a diff that patches a fenced file.
            # Mirrors the diff-scoped exception in
            # frontend/src/components/fenceScanner.ts matchFenceClose.
            if (stripped.startswith('```')
                    and tracker.get('in_block')
                    and (tracker.get('block_type') or '').lower()
                    in _FENCE_BEARING_BLOCK_TYPES
                    and tracker.get('fence_indent', 0) == 0
                    and _indent > 0):
                logger.debug(
                    f"🔍 TRACKER: indented fence inside "
                    f"{tracker['block_type']} body is content, not a fence"
                )
                continue
            if stripped.startswith('```'):
                # Count ALL leading backticks (handles ````, `````, etc.)
                backtick_count = len(stripped) - len(stripped.lstrip('`'))
                # Extract language/type AFTER all leading backticks
                lang_or_type = stripped[backtick_count:].strip()
                
                # A recognised base language followed by a variant modifier
                # ("html-mockup figure") is a real opener, not prose. Reduce it
                # to the base language before the space-suppression heuristic
                # below sees it — that heuristic cannot distinguish the two,
                # and treating a modified fence as prose leaves the tracker
                # wedged open past the block's real closer.
                if ' ' in lang_or_type:
                    _base = fence_base_lang(lang_or_type)
                    if _base in _MODIFIER_BEARING_BLOCK_TYPES:
                        lang_or_type = _base

                if lang_or_type:
                    # 2a-narrow: an info string containing a space is almost
                    # certainly prose that happens to start a line with the
                    # fence marker (a wrapped sentence, or the model quoting
                    # ```diff to discuss it), NOT a real opener — genuine
                    # info strings are single tokens (python, diff, tsx).
                    # Suppress the spurious open ONLY when not already in a
                    # block, so the in-block close/reopen recovery heuristics
                    # below are untouched. The step-1 stop-reason gate
                    # backstops the rare malformed same-line-content fence.
                    if ' ' in lang_or_type and not tracker['in_block']:
                        continue
                    # Inside an open fence, a lang-tagged fence line with
                    # FEWER backticks than the opener is content, not a new
                    # opener (CommonMark). Without this check, a wide fence
                    # quoting a narrower one (``````plotly wrapping ```plotly)
                    # is misread: the inner opener "implicitly closes" the
                    # outer block, the inner closer closes the wrong fence,
                    # and the real outer closer re-opens as a bare fence —
                    # leaving in_block=True at stream end and triggering the
                    # tool-suppressed continuation loop.
                    if tracker['in_block'] and backtick_count < tracker.get('backtick_count', 3):
                        continue  # content of the enclosing wider fence
                    # Same-or-wider lang-tagged fence while in a block: keep
                    # the implicit close/reopen recovery heuristic — it
                    # handles model errors like ```mermaid\n…\n```vega-lite
                    # (missing closer between blocks).
                    if tracker['in_block']:
                        logger.debug(f"🔍 TRACKER: Implicitly closing {tracker['block_type']} block, opening {lang_or_type} block")
                    if not _LANG_TAG_RE.match(lang_or_type):
                        # Implausible tag (likely prose with stray backticks).
                        # Treat as untyped fence rather than letting the
                        # value flow into continuation-prompt interpolation.
                        logger.debug(
                            f"🔍 TRACKER: Rejecting implausible language tag "
                            f"{lang_or_type[:60]!r}; treating as untyped fence"
                        )
                        tracker['in_block'] = True
                        tracker['block_type'] = None
                        tracker['backtick_count'] = backtick_count
                        tracker['fence_indent'] = _indent
                        tracker['accumulated_content'] = line + '\n'
                        tracker['fence_transitions'] = tracker.get('fence_transitions', 0) + 1
                        continue
                    tracker['in_block'] = True
                    tracker['block_type'] = lang_or_type
                    tracker['backtick_count'] = backtick_count
                    tracker['fence_indent'] = _indent
                    tracker['accumulated_content'] = line + '\n'
                    tracker['fence_transitions'] = tracker.get('fence_transitions', 0) + 1
                    logger.debug(f"🔍 TRACKER: Opened {lang_or_type} block ({backtick_count} backticks)")
                elif tracker['in_block']:
                    # No language specifier and we're in a block - closing fence candidate.
                    # CommonMark: closing fence must have >= opening backtick count.
                    if backtick_count < tracker.get('backtick_count', 3):
                        continue  # Not enough backticks to close this block
                    tracker['in_block'] = False
                    tracker['block_type'] = None
                    tracker['backtick_count'] = 0
                    tracker['fence_indent'] = 0
                    tracker['fence_transitions'] = tracker.get('fence_transitions', 0) + 1
                    logger.debug(f"🔍 TRACKER: Closed block ({backtick_count} backticks)")
                else:
                    # No language specifier and not currently in a block —
                    # this is a CommonMark-valid bare fence opener (e.g.
                    # ```` on its own line). Previously ignored, which meant
                    # bare-fence blocks were never tracked, so nested-viz
                    # protection and fence-spacing guards didn't apply
                    # inside them. Track it as an untyped block so the
                    # rest of the pipeline knows we're inside a fence.
                    tracker['in_block'] = True
                    tracker['block_type'] = None  # untyped
                    tracker['backtick_count'] = backtick_count
                    tracker['fence_indent'] = _indent
                    tracker['accumulated_content'] = line + '\n'
                    tracker['fence_transitions'] = tracker.get('fence_transitions', 0) + 1
                    logger.debug(
                        f"🔍 TRACKER: Opened untyped bare fence "
                        f"({backtick_count} backticks)"
                    )

        if _tail_before is not None:
            tracker['_partial_line'] = lines[-1]
            tracker['_partial_before'] = _tail_before
            tracker['_partial_after'] = _snap()

        # Log state changes for debugging
        if was_in_block != tracker.get('in_block') or was_block_type != tracker.get('block_type'):
            logger.debug(f"🔍 TRACKER_STATE_CHANGE: {was_block_type or 'none'}[{was_in_block}] → {tracker.get('block_type') or 'none'}[{tracker.get('in_block')}]")
            logger.debug(f"🔍 TRACKER_TEXT: Processing text: {repr(text[:100])}")

    # Pre-compiled pattern for fence normalization.
    # Matches 3+ backticks followed by a language identifier (letter then word chars/hyphens)
    # that are preceded by a non-newline character — but only when the backticks
    # appear AT THE START OF A LINE (preceded by only optional whitespace, then a
    # newline). This rejects mid-line triple-backticks that are part of an
    # inline-code span quoting a fence (e.g. prose like
    # "the (e.g. ```diff, ```python) marker"), which CommonMark does NOT treat
    # as fence openers but the prior pattern incorrectly normalized.
    # The capture splits the match: \1 = preceding non-newline char on the
    # earlier line, \2 = newline+optional-whitespace+fence — so substitution
    # \1\n\n\2 still inserts the desired blank line.
    _FENCE_GLUED_RE = re.compile(r'([^\n])(`{3,}[a-zA-Z][\w-]*)(?=\s|$)')
    _FENCE_SINGLE_NL_RE = re.compile(r'(?<!\n)\n(`{3,}[a-zA-Z][\w-]*)(?=\s|$)')
    # A fence opener already at line start (<=3 spaces of indent), any info.
    _FENCE_LINE_OPEN_RE = re.compile(r'^( {0,3})(`{3,}|~{3,})([^\n]*)$', re.M)
    # The fence run at a known opener position, for sizing its closer.
    _FENCE_RUN_RE = re.compile(r'( {0,3})(`{3,}|~{3,})')

    def _normalize_fence_spacing(self, text: str, code_block_tracker: dict, *,
                                 preceding: str = '') -> str:
        """Ensure fenced code block openings are preceded by a blank line.

        Markdown renderers require a blank line before a fenced code block
        for it to be recognised as a block-level element.  Models sometimes
        omit this, producing output like::

            The failure spans four layers:```mermaid

        This method normalizes such cases to::

            The failure spans four layers:

            ```mermaid

        Only *opening* fences (those carrying a language tag) are touched.
        Text inside an already-open code block is never modified.

        Nor is text inside an inline code span.  A candidate preceded, in
        the same paragraph, by a backtick run with no equal-length partner
        is left alone: it is either the content of a span whose closer has
        not streamed yet, or a span closed later in this chunk.  Inserting
        a blank line there once turned the interior of ```` ```diff ````
        into a real fence opener and wedged the tracker open.  ``preceding``
        is the text already accumulated this iteration, so the check sees
        a span opener that arrived in an earlier chunk.
        """
        if '`' not in text or code_block_tracker.get('in_block'):
            return text

        from app.utils.inline_code_spans import has_unmatched_run, last_paragraph

        prefix = last_paragraph(preceding) if preceding else ''

        def _outside_span(m: re.Match, fence_group: int) -> bool:
            return not has_unmatched_run(
                last_paragraph(prefix + m.string[:m.start(fence_group)]))

        def _indented_line_start(m: re.Match) -> bool:
            # Only whitespace between the start of the line and the fence:
            # " ```bash" is already a valid indented fence, or a diff context
            # line holding one -- nothing is glued to it.  The line may have
            # begun in an earlier chunk, so when this chunk has no newline
            # before the match the tail of ``preceding`` supplies the head.
            before = m.string[:m.start(2)]
            nl = before.rfind('\n')
            head = before[nl + 1:] if nl >= 0 else prefix.rsplit('\n', 1)[-1] + before
            return head.strip() == ''

        def _glued(m: re.Match) -> bool:
            # Case 1: non-newline character directly before fence opening.
            return _outside_span(m, 2) and not _indented_line_start(m)

        def _single_nl(m: re.Match) -> bool:
            # Case 2: single newline before fence opening.  At offset 0 the
            # (?<!\n) lookbehind cannot see the previous chunk; if that chunk
            # ended in a newline the blank line is already complete.
            if m.start() == 0 and preceding.endswith('\n'):
                return False
            return _outside_span(m, 1)

        def _line_opener(pos: int) -> Optional[re.Match]:
            for m in self._FENCE_LINE_OPEN_RE.finditer(text, pos):
                if m.start() == 0 and preceding and not preceding.endswith('\n'):
                    continue  # the line began in the previous chunk: mid-line
                if m.group(2)[0] == '`' and '`' in m.group(3):
                    continue  # backtick in info string: a code span, not a fence
                return m
            return None

        # Walk the chunk in order.  The tracker only says the chunk STARTS
        # outside a block; from the first opener on (already at line start,
        # or made one here) everything up to its closing fence is block
        # content and is copied verbatim.  Normalising the whole chunk split
        # a mermaid label quoting "```diff" onto its own line whenever the
        # mermaid opener and that label arrived in the same chunk, and the
        # label sat past a blank line (so the inline-span guard, which is
        # paragraph-scoped, could not see the opener).
        out: List[str] = []
        pos = 0
        while pos < len(text):
            cands = []
            g = next((m for m in self._FENCE_GLUED_RE.finditer(text, pos) if _glued(m)), None)
            if g:
                cands.append((g.start(2), 0, 'glued', g))
            s = next((m for m in self._FENCE_SINGLE_NL_RE.finditer(text, pos) if _single_nl(m)), None)
            if s:
                cands.append((s.start(1), 0, 'nl', s))
            o = _line_opener(pos)
            if o:
                cands.append((o.start(2), 1, 'line', o))
            if not cands:
                out.append(text[pos:])
                break
            _, _, kind, m = min(cands, key=lambda c: (c[0], c[1]))
            if kind == 'glued':
                out.append(text[pos:m.start()] + m.group(1) + '\n\n')
                fence_at = m.start(2)
            elif kind == 'nl':
                out.append(text[pos:m.start()] + '\n\n')
                fence_at = m.start(1)
            else:
                out.append(text[pos:m.start()])
                fence_at = m.start()
            run_m = self._FENCE_RUN_RE.match(text, fence_at)
            indent, run = run_m.group(1), run_m.group(2)
            eol = text.find('\n', fence_at)
            if eol < 0:
                out.append(text[fence_at:])
                break
            # The closer sits at the opener's indent or less: a " ```" diff
            # context line inside a column-0 diff block is content, as the
            # tracker already reads it.
            close_re = re.compile(
                r'^ {0,%d}%s{%d,}[ \t]*$' % (len(indent), re.escape(run[0]), len(run)), re.M)
            close = close_re.search(text, eol + 1)
            if close is None:
                out.append(text[fence_at:])
                break
            out.append(text[fence_at:close.end()])
            pos = close.end()
        normalized = ''.join(out)

        if normalized != text:
            logger.debug(f"🔍 FENCE_NORMALIZE: Inserted blank line before code fence")

        return normalized

    async def _continue_incomplete_code_block(
        self,
        conversation: List[Dict[str, Any]], 
        code_block_tracker: Dict[str, Any],
        system_content: Optional[str],
        mcp_manager,
        start_time: float,
        assistant_text: str,
        resume_prompt: Optional[str] = None,
        strip_leading_fence: bool = True,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Continue an interrupted response by making a new API call.

        The default wording targets an unclosed code fence.  Callers
        recovering a stream that a transient fault cut short pass
        ``resume_prompt`` to replace that wording, and
        ``strip_leading_fence=False`` so a legitimate opening fence at the
        start of the continuation is not mistaken for a redundant header.
        """
        try:
            from app.providers.base import TextDelta, StreamEnd

            block_type = code_block_tracker['block_type']
            fence_width = code_block_tracker.get('backtick_count', 3)
            closing_fence = '`' * fence_width
            # ``block_type`` may legitimately be ``None`` when the fence
            # tracker recorded an untyped bare-fence opener (``\`\`\``` with
            # no language).  Treat that as a generic code block in the
            # prompt rather than f-stringing the literal word "None" into
            # user-visible text.
            block_type_label = block_type if block_type else 'code'
            # Open-ended continuation prompt.  The previous wording
            # ("Output ONLY the continuation ... no explanations") format-locked
            # the model into producing fenced content even when the "incomplete"
            # block was actually a malformed/hallucinated fence (e.g. a
            # ```python block with fabricated tool-result output that the
            # fence-counter mistook for an unclosed real block).  That framing
            # had no escape hatch for the model to refuse or correct, which
            # actively prompted further hallucination.
            #
            # The new wording: tell the model what we observed, ask it to
            # continue if appropriate, and explicitly permit it to explain
            # instead if the apparent open fence was unintentional.
            if block_type == 'diff':
                continuation_prompt = (
                    f"Your previous response appears to have left an unclosed diff block. "
                    f"If the diff is genuinely incomplete, continue it from where it left off, "
                    f"maintaining + and - line prefixes, and close it with {closing_fence}. "
                    f"If instead the apparent open fence was unintentional (for example a "
                    f"malformed or hallucinated block, or a stray fence in narrative text), "
                    f"please say so and clarify what you actually meant — do not invent diff "
                    f"content to satisfy the format."
                )
            else:
                continuation_prompt = (
                    f"Your previous response appears to have left an unclosed {block_type_label} "
                    f"code block. If the block is genuinely incomplete, continue it from where "
                    f"it left off and close it with {closing_fence}. If instead the apparent "
                    f"open fence was unintentional (for example a malformed or hallucinated "
                    f"block, or a stray fence in narrative text), please say so and clarify "
                    f"what you actually meant — do not invent code to satisfy the format."
                )
            # A caller-supplied resume prompt (interrupted-stream recovery)
            # replaces the fence-derived wording above.
            if resume_prompt is not None:
                continuation_prompt = resume_prompt
            
            continuation_conversation = conversation.copy()
            
            # Check if model supports assistant message prefill
            supports_prefill = self.model_config.get('supports_assistant_prefill', True)
            
            if assistant_text.strip() and supports_prefill:
                # Use text truncated to last complete line as assistant prefill
                lines = assistant_text.split('\n')
                if lines and lines[-1].strip():
                    lines = lines[:-1]
                cleaned_text = '\n'.join(lines)
                
                if continuation_conversation and continuation_conversation[-1].get('role') == 'assistant':
                    continuation_conversation[-1]['content'] = [{"type": "text", "text": cleaned_text}]
                else:
                    continuation_conversation.append({"role": "assistant", "content": [{"type": "text", "text": cleaned_text}]})
            elif assistant_text.strip():
                # For models without prefill support, include context in the user prompt
                lines = assistant_text.split('\n')
                context_size = 60
                last_lines = '\n'.join(lines[-context_size:]) if len(lines) > context_size else '\n'.join(lines)
                continuation_prompt = (
                    f"Your previous response was interrupted and ended with:\n```\n{last_lines}\n```\n\n"
                    f"Continue from where you left off. Do NOT repeat any of the content shown above. "
                    f"Begin your output with the very next line after the content above.\n\n{continuation_prompt}"
                )
            
            continuation_conversation.append({"role": "user", "content": continuation_prompt})
            
            logger.info(f"🔄 CONTINUATION: Making API call to continue {block_type} block")
            
            # Yield initial heartbeat
            yield {
                'type': 'heartbeat',
                'heartbeat': True,
                'timestamp': f"{int((time.time() - start_time) * 1000)}ms"
            }
            
            # Use provider abstraction for continuation
            from app.providers.base import ProviderConfig
            # Respect per-model capability: some models (e.g. Opus 4.7) reject
            # `temperature` with a 400 ValidationException. Only include it when
            # the model supports it.
            unsupported = set((self.model_config or {}).get("unsupported_parameters", []))
            # Echoed signed thinking is bound to the tools array and thinking
            # config of the request that produced it.  Sent with neither, a
            # continuation is rejected on Opus 5.6 ("Invalid signature in
            # thinking block", measured 2026-12-22).  Re-send the turn's last
            # tools with tool_choice none: the model keeps its reasoning and
            # still cannot call a tool.
            _keep_thinking = bool(
                self.provider.supports_feature('thinking_passback')
                and getattr(self, '_turn_request_tools', None)
                and any(isinstance(b, dict) and b.get('type') in ('thinking', 'redacted_thinking')
                        for m in continuation_conversation
                        if isinstance(m, dict) and isinstance(m.get('content'), list)
                        for b in m['content']))
            continuation_config = ProviderConfig(
                max_output_tokens=self.model_config.get('max_output_tokens', 2000) if self.model_config else 2000,
                temperature=None if ("temperature" in unsupported or _keep_thinking) else 0.1,
                enable_cache=False,
                suppress_tools=not _keep_thinking,
                tool_choice="none" if _keep_thinking else None,
                thinking=getattr(self, '_turn_request_thinking', None) if _keep_thinking else None,
                model_config=self.model_config or {},
            )
            
            # Send heartbeat after getting response object (before first chunk)
            yield {
                'type': 'heartbeat',
                'heartbeat': True,
                'timestamp': f"{int((time.time() - start_time) * 1000)}ms"
            }
            
            accumulated_start = ""
            # Pre-marking the header as filtered skips the redundant-fence
            # strip entirely, so non-fence resumes keep their first line.
            header_filtered = not strip_leading_fence
            chunk_count = 0
            continuation_buffer = ""  # Buffer for continuation chunks
            
            async for stream_event in self.provider.stream_response(
                continuation_conversation, system_content,
                (self._turn_request_tools if _keep_thinking else []), continuation_config
            ):
                # Send heartbeat every 10 chunks to keep connection alive
                chunk_count += 1
                if chunk_count % 10 == 0:
                    yield {
                        'type': 'heartbeat',
                        'heartbeat': True,
                        'timestamp': f"{int((time.time() - start_time) * 1000)}ms"
                    }
                
                if isinstance(stream_event, StreamEnd):
                    break
                if not isinstance(stream_event, TextDelta):
                    continue

                text = stream_event.content
                if text:
                        
                        # Buffer continuation text to avoid tiny chunks
                        continuation_buffer += text
                        
                        # Only yield when we have a substantial amount or hit a major boundary
                        should_yield = (
                            len(continuation_buffer) >= 200 or  # Substantial chunk size
                            '```\n' in continuation_buffer or  # Complete code block boundary
                            continuation_buffer.count('\n') >= 5  # Multiple complete lines
                        )
                        
                        if not should_yield:
                            continue
                        
                        text = continuation_buffer
                        continuation_buffer = ""
                        
                        if not header_filtered:
                            accumulated_start += text
                            
                            if '\n' in accumulated_start or len(accumulated_start) > 20:
                                if accumulated_start.strip().startswith('```'):
                                    lines = accumulated_start.split('\n', 1)
                                    if len(lines) > 1:
                                        remaining_text = '\n' + lines[1]  # Preserve the newline
                                        header_type = lines[0].strip()
                                        logger.info(f"🔄 FILTERED: Removed redundant {header_type} from continuation")
                                    else:
                                        remaining_text = ""
                                    
                                    if remaining_text:
                                        yield {
                                            'type': 'text',
                                            'content': remaining_text,
                                            'timestamp': f"{int((time.time() - start_time) * 1000)}ms",
                                            'continuation': True
                                        }
                                else:
                                    yield {
                                        'type': 'text',
                                        'content': accumulated_start,
                                        'timestamp': f"{int((time.time() - start_time) * 1000)}ms",
                                        'continuation': True
                                    }
                                
                                header_filtered = True
                        else:
                            if text:
                                yield {
                                    'type': 'text',
                                    'content': text,
                                    'timestamp': f"{int((time.time() - start_time) * 1000)}ms",
                                    'continuation': True
                                }
            
            # Flush any remaining buffered content
            if continuation_buffer:
                yield {
                    'type': 'text',
                    'content': continuation_buffer,
                    'timestamp': f"{int((time.time() - start_time) * 1000)}ms",
                    'continuation': True
                }
        
        except (OSError, RuntimeError, asyncio.TimeoutError, ValueError) as e:
            logger.error(f"🔄 CONTINUATION: Error in continuation: {e}")
