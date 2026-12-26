"""
Centralized registry of all ZIYA_* environment variables.

Every ZIYA_* env var used anywhere in the codebase must be declared here.
This is the single source of truth for names, types, defaults, and
documentation.  New vars added without a registry entry will be caught
by the lint script (scripts/lint_env_vars.py).

Usage from application code::

    from app.config.env_registry import ziya_env

    root = ziya_env("ZIYA_USER_CODEBASE_DIR")       # str, with default
    mcp  = ziya_env("ZIYA_ENABLE_MCP")               # auto-parsed bool
    temp = ziya_env("ZIYA_TEMPERATURE")               # auto-parsed float
    depth = ziya_env("ZIYA_MAX_DEPTH")                # auto-parsed int

The ``ziya_env`` helper validates the key exists in the registry and
coerces the raw string to the declared type.  Direct ``os.environ.get``
calls for ZIYA_* keys should be migrated over time — but this is NOT
enforced at runtime to keep the migration non-breaking.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, List, Optional


class EnvCategory(str, Enum):
    """Grouping for env vars — used in docs and --info output."""
    CORE = "core"
    PATHS = "paths"
    MODEL = "model"
    MODEL_PARAMS = "model_params"
    AWS = "aws"
    MCP = "mcp"
    FEATURES = "features"
    DIFF = "diff"
    GROUNDING = "grounding"
    SECURITY = "security"
    LOGGING = "logging"
    INTERNAL = "internal"


@dataclass(frozen=True)
class EnvVar:
    """Declaration of a single ZIYA_* environment variable."""
    name: str
    type: type                        # str, int, float, bool
    default: Any                      # None means "required at point of use"
    category: EnvCategory
    description: str
    cli_flag: Optional[str] = None    # corresponding --flag if any
    user_facing: bool = True          # False for internal startup flags
    deprecated_by: Optional[str] = None  # set if this var is superseded


# ---------------------------------------------------------------------------
# THE REGISTRY — alphabetical within each category.
# ---------------------------------------------------------------------------

_VARS: List[EnvVar] = [
    # ── Core ──────────────────────────────────────────────────────────────
    EnvVar("ZIYA_MODE", str, "server", EnvCategory.CORE,
           "Execution mode: 'server', 'chat', or 'debug'."),
    EnvVar("ZIYA_EDITION", str, "Community Edition", EnvCategory.CORE,
           "Edition label shown in UI and --version output."),
    EnvVar("ZIYA_HOME", str, "~/.ziya", EnvCategory.CORE,
           "Root directory for Ziya user data (sessions, caches, projects)."),
    EnvVar("ZIYA_PORT", int, 6969, EnvCategory.CORE,
           "Port for the Ziya web server.", cli_flag="--port"),
    EnvVar("ZIYA_THEME", str, "light", EnvCategory.CORE,
           "UI theme: 'light' or 'dark'."),

    # ── Paths ─────────────────────────────────────────────────────────────
    EnvVar("ZIYA_USER_CODEBASE_DIR", str, None, EnvCategory.PATHS,
           "Absolute path to the project root directory.", cli_flag="--root"),
    EnvVar("ZIYA_TEMPLATES_DIR", str, None, EnvCategory.PATHS,
           "Path to the HTML templates directory (set automatically)."),
    EnvVar("ZIYA_INCLUDE_DIRS", str, "", EnvCategory.PATHS,
           "Comma-separated external paths to include in the file tree.",
           cli_flag="--include"),
    EnvVar("ZIYA_INCLUDE_ONLY_DIRS", str, "", EnvCategory.PATHS,
           "Comma-separated paths; only these directories are shown.",
           cli_flag="--include-only"),
    EnvVar("ZIYA_ADDITIONAL_EXCLUDE_DIRS", str, "", EnvCategory.PATHS,
           "Comma-separated directories to exclude from scanning.",
           cli_flag="--exclude"),

    # ── Model / Endpoint ──────────────────────────────────────────────────
    EnvVar("ZIYA_ENDPOINT", str, "bedrock", EnvCategory.MODEL,
           "Model provider: 'bedrock', 'google', 'openai', 'anthropic', 'zai', 'meta', or 'local'.",
           cli_flag="--endpoint"),
    EnvVar("ZIYA_MODEL", str, None, EnvCategory.MODEL,
           "Model alias (e.g. 'sonnet4.0', 'gemini-3.1-pro').",
           cli_flag="--model"),
    EnvVar("ZIYA_MODEL_ID_OVERRIDE", str, None, EnvCategory.MODEL,
           "Override the resolved model ID directly (advanced).",
           cli_flag="--model-id"),
    EnvVar("ZIYA_LOCAL_MODEL_URL", str, "http://localhost:11434", EnvCategory.MODEL,
           "Base URL of a local OpenAI-compatible server for --endpoint local "
           "(Ollama :11434, DwarfStar/oMLX :8000, LM Studio :1234, llama-server :8080). '/v1' is added if missing."),
    EnvVar("ZIYA_LOCAL_MODEL", str, "qwen2.5-coder:7b", EnvCategory.MODEL,
           "Model name to request from the local server (as the server names it)."),
    EnvVar("ZIYA_LOCAL_TOKEN_LIMIT", int, None, EnvCategory.MODEL,
           "Optional CEILING on the local model's context window. By default Ziya "
           "reads the model's full context length from the server and uses all of "
           "it (sending Ollama options.num_ctx to match); set this only if the full "
           "window's KV cache does not fit in memory."),
    EnvVar("ZIYA_LOCAL_RUNTIME", str, None, EnvCategory.MODEL,
           "Force the local runtime for metadata discovery: 'ollama', 'lmstudio' or 'omlx'. "
           "Auto-detected when unset."),
    EnvVar("ZIYA_LOCAL_API_KEY", str, None, EnvCategory.MODEL,
           "Bearer token for a local server that requires one (sent only after a "
           "keyless GET /v1/models was refused). An oMLX key is read automatically "
           "from OMLX_API_KEY or auth.api_key in its settings.json, so this is "
           "needed only for other runtimes or a remote host."),

    # ── Model Parameters ──────────────────────────────────────────────────
    EnvVar("ZIYA_TEMPERATURE", float, None, EnvCategory.MODEL_PARAMS,
           "Sampling temperature (0.0-1.0 for most models).",
           cli_flag="--temperature"),
    EnvVar("ZIYA_TOP_K", int, None, EnvCategory.MODEL_PARAMS,
           "Top-k sampling (0-500, Claude only).", cli_flag="--top-k"),
    EnvVar("ZIYA_TOP_P", float, None, EnvCategory.MODEL_PARAMS,
           "Top-p / nucleus sampling.", cli_flag="--top-p"),
    EnvVar("ZIYA_MAX_OUTPUT_TOKENS", int, None, EnvCategory.MODEL_PARAMS,
           "Maximum tokens the model may generate per response.",
           cli_flag="--max-output-tokens"),
    EnvVar("ZIYA_MAX_TOKENS", int, None, EnvCategory.MODEL_PARAMS,
           "Legacy alias for ZIYA_MAX_OUTPUT_TOKENS.",
           deprecated_by="ZIYA_MAX_OUTPUT_TOKENS"),
    EnvVar("ZIYA_MAX_INPUT_TOKENS", int, None, EnvCategory.MODEL_PARAMS,
           "Maximum input tokens (set via frontend settings panel)."),
    EnvVar("ZIYA_THINKING_MODE", bool, False, EnvCategory.MODEL_PARAMS,
           "Enable thinking/chain-of-thought mode when the model supports it."),
    EnvVar("ZIYA_THINKING_LEVEL", str, None, EnvCategory.MODEL_PARAMS,
           "Thinking level for Gemini 3 models: 'low', 'medium', 'high'.",
           cli_flag="--thinking-level"),
    EnvVar("ZIYA_THINKING_EFFORT", str, None, EnvCategory.MODEL_PARAMS,
           "Thinking effort for Claude 4.6+ adaptive thinking: "
           "'low', 'medium', 'high', 'max'."),
    EnvVar("ZIYA_THINKING_DISPLAY", str, "summary", EnvCategory.MODEL_PARAMS,
           "How much reasoning to stream back when thinking is on: "
           "'quiet' (none), 'summary', or 'full'. Backends that cannot "
           "honour a tier fall back to the nearest one they can."),
    EnvVar("ZIYA_THINKING_BUDGET", int, 16000, EnvCategory.MODEL_PARAMS,
           "Token budget for extended thinking (Bedrock streaming)."),

    # ── Network ───────────────────────────────────────────────────────────
    EnvVar("ZIYA_PROXY", str, None, EnvCategory.CORE,
           "HTTP(S) proxy URL for outbound AI-provider traffic. "
           "Fans out to HTTPS_PROXY/HTTP_PROXY at startup.", cli_flag="--proxy"),
    EnvVar("ZIYA_CA_BUNDLE", str, None, EnvCategory.CORE,
           "Path to a PEM CA bundle for outbound TLS (TLS-intercepting proxies). "
           "Fans out to AWS_CA_BUNDLE, SSL_CERT_FILE, and REQUESTS_CA_BUNDLE.",
           cli_flag="--ca-bundle"),

    # ── AWS ───────────────────────────────────────────────────────────────
    EnvVar("ZIYA_AWS_PROFILE", str, None, EnvCategory.AWS,
           "AWS credential profile name for Bedrock.", cli_flag="--profile"),

    # ── MCP ───────────────────────────────────────────────────────────────
    EnvVar("ZIYA_ENABLE_MCP", bool, True, EnvCategory.MCP,
           "Enable MCP (Model Context Protocol) server integration.",
           cli_flag="--mcp / --no-mcp"),
    EnvVar("ZIYA_TOOL_TIMEOUT", int, 120, EnvCategory.MCP,
           "Default timeout (seconds) for individual MCP tool executions."),
    EnvVar("ZIYA_TOOL_SENTINEL", str, "TOOL_SENTINEL", EnvCategory.MCP,
           "XML tag name used for tool call boundaries in streaming."),
    EnvVar("ZIYA_MAX_TOOLS_PER_ROUND", int, 5, EnvCategory.MCP,
           "Maximum tool calls the model may make in a single round."),
    EnvVar("ZIYA_SECURE_MCP", bool, False, EnvCategory.MCP,
           "Enforce strict MCP result signing and verification."),
    EnvVar("ZIYA_MAX_TOOL_ITERATIONS", int, 1000, EnvCategory.MCP,
           "Maximum agentic loop iterations per streaming response."),
    EnvVar("ZIYA_MAX_TOOL_ITERATIONS_INTERACTIVE", int, 200, EnvCategory.MCP,
           "Maximum agentic loop iterations for an interactive prompt, where a "
           "human is waiting on the result. Applies only to the interactive CLI "
           "chat path; task cards, goals and delegates are batch work and use "
           "ZIYA_MAX_TOOL_ITERATIONS. Setting ZIYA_MAX_TOOL_ITERATIONS "
           "explicitly overrides this and applies to both modes."),
    EnvVar("ZIYA_CHAT_TURN_DISCONNECT_GRACE_SECS", int, 60, EnvCategory.MCP,
           "How long a chat turn keeps running after its last viewer "
           "disconnects (tab reload, window close) before it is cancelled. "
           "A reconnect within the window resumes it with a replay. Suspended "
           "while the turn is waiting on a human decision, and irrelevant to "
           "an explicit Stop, which cancels immediately."),
    EnvVar("ZIYA_CHAT_TURN_UNWATCHED_GRACE_SECS", int, 0, EnvCategory.MCP,
           "Disconnect grace for a chat turn that has already run a tool "
           "(agentic or headless work). 0 means such a turn is never "
           "cancelled for lack of a viewer; it stays bounded by the iteration "
           "and per-turn tool-call ceilings. A positive value cancels it "
           "after that many seconds with no viewer. Tool-less turns use "
           "ZIYA_CHAT_TURN_DISCONNECT_GRACE_SECS."),
    EnvVar("ZIYA_CHAT_TURN_RECORD_RETENTION_HOURS", int, 168, EnvCategory.MCP,
           "How long the on-disk chat turn records in ~/.ziya/chat_turns/ are "
           "kept. A record lets a tab replay a turn that finished, or was "
           "interrupted by a restart, after it left the server's memory."),
    EnvVar("ZIYA_GIT_PROVENANCE_TRAILER", bool, True, EnvCategory.MCP,
           "Append a 'Co-authored-by: Ziya v<version> (<model>/<endpoint>)' "
           "trailer to commits made by the git builtin tool. Set false to "
           "commit the message as written."),
    EnvVar("ZIYA_MAX_TOOLS_PER_TURN", int, 1000, EnvCategory.MCP,
           "Per-turn circuit breaker: maximum tool invocations allowed within "
           "a single streaming response (one user turn) before further calls "
           "are refused. Resets at the start of every turn, so it never locks "
           "a long-running conversation out of tools. Guards against prompt-"
           "injection / hallucination loops chaining tools at machine speed "
           "(OWASP Agentic AI AG03). 0 disables the ceiling."),
    EnvVar("ZIYA_MCP_ENV_PASSTHROUGH", str, None, EnvCategory.MCP,
           "Comma-separated list of additional parent environment variable "
           "names to forward to MCP server subprocesses. By default "
           "credential-bearing vars (AWS_*, MIDWAY_*, and any name containing "
           "TOKEN/SECRET/PASSWORD/CREDENTIAL/ACCESS_KEY/API_KEY) are stripped "
           "before launching MCP servers, which are treated as untrusted."),

    # ── Features ──────────────────────────────────────────────────────────
    EnvVar("ZIYA_ENABLE_AST", bool, False, EnvCategory.FEATURES,
           "Enable AST-based code understanding.", cli_flag="--ast"),
    EnvVar("ZIYA_AST_RESOLUTION", str, "medium", EnvCategory.FEATURES,
           "AST context resolution level: 'disabled', 'minimal', 'medium', "
           "'detailed', 'comprehensive'.", cli_flag="--ast-resolution"),
    EnvVar("ZIYA_AST_TIMEOUT", float, 180, EnvCategory.FEATURES,
           "Timeout in seconds for full AST indexing pass."),
    EnvVar("ZIYA_AST_FILE_CAP", int, 50000, EnvCategory.FEATURES,
           "Maximum number of files the AST indexer will process."),
    EnvVar("ZIYA_AST_INDEX_IN_PROCESS", bool, False, EnvCategory.FEATURES,
           "Parse files for the AST index in the server process instead of "
           "a child process (the child keeps parsing off the server's GIL)."),
    EnvVar("ZIYA_EPHEMERAL_MODE", bool, False, EnvCategory.FEATURES,
           "Don't persist conversations or data beyond the current session.",
           cli_flag="--ephemeral"),
    EnvVar("ZIYA_USE_DIRECT_STREAMING", bool, False, EnvCategory.FEATURES,
           "Use direct Bedrock streaming (legacy toggle, largely superseded)."),
    EnvVar("ZIYA_ENABLE_NOVA_GROUNDING", bool, False, EnvCategory.FEATURES,
           "Enable the Nova Web Grounding tool for web search."),
    EnvVar("ZIYA_ENABLE_MEMORY", bool, True, EnvCategory.FEATURES,
           "Enable persistent cross-session memory.", cli_flag="--memory"),
    EnvVar("ZIYA_YOLO_MODE", bool, False, EnvCategory.FEATURES,
           "Auto-approve all file writes without confirmation.",
           cli_flag="--yolo"),
    EnvVar("ZIYA_PREFER_REGIONAL_INFERENCE", bool, False, EnvCategory.FEATURES,
           "Prefer regional inference profiles over cross-region for Bedrock."),
    EnvVar("ZIYA_WHISPER_MODEL", str, "base", EnvCategory.FEATURES,
           "Local faster-whisper model used for voice transcription."),
    EnvVar("ZIYA_WHISPER_DEVICE", str, "cpu", EnvCategory.FEATURES,
           "Device used for voice transcription: 'cpu', 'cuda', or 'auto'."),
    EnvVar("ZIYA_WHISPER_COMPUTE_TYPE", str, "int8", EnvCategory.FEATURES,
           "CTranslate2 compute type used by faster-whisper, such as 'int8', "
           "'float16', or 'default'."),
    EnvVar("ZIYA_TRANSCRIBE_MAX_MB", int, 1024, EnvCategory.FEATURES,
           "Largest audio file accepted for local voice transcription, in MB. "
           "The default fits a 30-minute 48 kHz stereo WAV."),
    EnvVar("ZIYA_BULK_SYNC_MAX_MB", int, 256, EnvCategory.FEATURES,
           "Largest request body accepted by /chats/bulk-sync, in MB. Other "
           "routes keep the 20 MB limit. The browser batches sync to ~8 MB, so "
           "this matters only for a single conversation over 20 MB."),
    EnvVar("ZIYA_DATASET_MAX_ROWS", int, 1_000_000, EnvCategory.FEATURES,
           "Most rows one dataset may hold: a file or inline rows given to "
           "dataset_register, and the result of an analyze query. A positive "
           "integer replaces the built-in limit."),

    # ── Diff Application ──────────────────────────────────────────────────
    EnvVar("ZIYA_ENABLE_DIFF_VALIDATION", bool, True, EnvCategory.DIFF,
           "Validate diffs before streaming completes."),
    EnvVar("ZIYA_AUTO_REGENERATE_INVALID_DIFFS", bool, True, EnvCategory.DIFF,
           "Automatically ask the model to regenerate failed diffs."),
    EnvVar("ZIYA_AUTO_ENHANCE_CONTEXT_ON_VALIDATION_FAILURE", bool, True,
           EnvCategory.DIFF,
           "Automatically add missing files to context when a diff fails."),
    EnvVar("ZIYA_DIFF_VIEW_TYPE", str, "unified", EnvCategory.DIFF,
           "Default diff view in the UI: 'unified' or 'split'."),
    EnvVar("ZIYA_DIFF_CONTEXT_SIZE", int, None, EnvCategory.DIFF,
           "Override the number of context lines used in diff matching."),
    EnvVar("ZIYA_DIFF_SEARCH_RADIUS", int, None, EnvCategory.DIFF,
           "Override the hunk search radius for fuzzy matching."),
    EnvVar("ZIYA_FORCE_DIFFLIB", bool, False, EnvCategory.DIFF,
           "Bypass system patch and always use Python difflib."),
    EnvVar("ZIYA_FORCE_DRY_RUN", bool, False, EnvCategory.DIFF,
           "Never write changes — dry-run all diff applications."),

    # ── Grounding ─────────────────────────────────────────────────────────
    EnvVar("ZIYA_GROUNDING_MODEL", str, "nova-2-lite", EnvCategory.GROUNDING,
           "Model key for Nova web grounding calls."),
    EnvVar("ZIYA_GROUNDING_REGION", str, "us-east-1", EnvCategory.GROUNDING,
           "AWS region for the grounding service."),

    # ── Embeddings / PDF RAG ──────────────────────────────────────────────
    EnvVar("ZIYA_EMBEDDING_PROVIDER", str, "auto", EnvCategory.GROUNDING,
           "Memory embedding provider: 'auto' (Bedrock Titan when ZIYA_ENDPOINT is "
           "bedrock, otherwise local bge-small-en-v1.5, downloaded once), 'bedrock', "
           "'local', or 'none' (keyword search only)."),
    EnvVar("ZIYA_EMBEDDING_MODEL", str, None, EnvCategory.GROUNDING,
           "Bedrock embedding model ID (Titan backend only)."),
    EnvVar("ZIYA_EMBEDDING_REGION", str, "us-east-1", EnvCategory.GROUNDING,
           "AWS region for the embedding service."),
    EnvVar("ZIYA_EMBEDDING_DIM", int, 256, EnvCategory.GROUNDING,
           "Titan embedding vector dimension (256, 512 or 1024).  The local "
           "model is always 384."),
    EnvVar("ZIYA_NODE_CROSS_LINK_SIMILARITY", float, 0.62, EnvCategory.GROUNDING,
           "Min mind-map node centroid cosine similarity to create a cross-link.  "
           "Set: raw cosine on the active model; unset: 0.62 on Titan's scale, converted."),
    EnvVar("ZIYA_MEMORY_INTERFERENCE_STALE_DAYS", int, 21, EnvCategory.GROUNDING,
           "Accelerated relevance-aging window (days) for high-interference "
           "redundant memories.  Below the 90-day idle ceiling; never above it "
           "(90 aligns with the Amazon idle-conversation retention policy)."),
    EnvVar("ZIYA_MEMORY_INTERFERENCE_SIMILARITY", float, 0.85, EnvCategory.GROUNDING,
           "Min cosine similarity for two active memories to interfere.  Set: raw "
           "cosine on the active model; unset: 0.85 on Titan's scale, converted."),
    EnvVar("ZIYA_MEMORY_CORE_POLICY", str, "relevance", EnvCategory.GROUNDING,
           "How the core memory tier injected each turn is chosen: 'relevance' "
           "ranks active memories by embedding similarity to the current question "
           "and recent human turns (replayed A/B: used@0.60 11-12% vs 1-2%); "
           "'store_order' is the previous priority-layer, file-order fill."),
    EnvVar("ZIYA_MEMORY_USE_THRESHOLD", float, 0.55, EnvCategory.GROUNDING,
           "Min cosine between a loaded memory and any ~300-char response window "
           "to count the memory as 'used' (drives importance and proposal "
           "promotion).  Calibrate from GET /api/v1/memory/feedback/stats.  Set: "
           "raw cosine on the active model; unset: 0.55 on Titan's scale, converted."),
    EnvVar("ZIYA_PDF_EMBEDDING_MODEL", str, "all-MiniLM-L6-v2", EnvCategory.GROUNDING,
           "Local sentence-transformer model for PDF search."),
    EnvVar("ZIYA_PDF_RAG_TOKEN_THRESHOLD", int, None, EnvCategory.GROUNDING,
           "Token threshold above which PDF RAG activates."),
    EnvVar("ZIYA_PDF_RAG_OBJECT_DENSITY_THRESHOLD", int, None, EnvCategory.GROUNDING,
           "Indirect-objects-per-page ratio above which a PDF under the "
           "page-count cutoff is still routed through PDF RAG (proxy for "
           "pdfplumber per-object resolution cost)."),

    # ── Security ──────────────────────────────────────────────────────────
    EnvVar("ZIYA_ENCRYPTION_KEY", str, None, EnvCategory.SECURITY,
           "Passphrase for at-rest encryption of stored conversations."),
    EnvVar("ZIYA_ENCRYPTION_KEY_PREVIOUS", str, None, EnvCategory.SECURITY,
           "The passphrase used before ZIYA_ENCRYPTION_KEY was changed. Set it "
           "for one start so the stored keys are re-wrapped under the new one."),
    EnvVar("ZIYA_RETENTION_OVERRIDE_DAYS", float, None, EnvCategory.SECURITY,
           "Minimum retention TTL in days, overriding stricter plugin policies."),
    EnvVar("ZIYA_AUTO_RECONCILE_CHATS", bool, False, EnvCategory.SECURITY,
           "Auto-remove cross-project chat shadow copies at startup. Off by "
           "default (warn-only): reconciliation deletes files, so it requires "
           "an explicit opt-in."),
    EnvVar("ZIYA_DISABLE_AUDIT_LOG", bool, False, EnvCategory.SECURITY,
           "Disable the MCP tool audit log."),
    EnvVar("ZIYA_DEVELOPER_MODE", bool, False, EnvCategory.SECURITY,
           "Developer mode: lets the model read Ziya's own stored state, "
           "decrypted, through state_list / state_read / state_query. Read "
           "once at server start; no CLI flag; a value from a .env file is "
           "ignored."),
    EnvVar("ZIYA_ALLOW_ALL_ENDPOINTS", bool, False, EnvCategory.SECURITY,
           "Bypass enterprise endpoint restrictions (dev/testing only)."),
    EnvVar("ZIYA_STRICT_ORIGIN", bool, False, EnvCategory.SECURITY,
           "Reject state-changing HTTP requests carrying no Origin/Referer "
           "header (recommended when binding to 0.0.0.0)."),
    EnvVar("ZIYA_ALLOWED_HOSTS", str, "", EnvCategory.SECURITY,
           "Host header names the server answers to besides the loopback "
           "names, comma-separated; '*' turns the Host check off. --host "
           "sets it for a non-loopback bind (app/utils/host_guard.py)."),
    EnvVar("ZIYA_CSP_MODE", str, "relaxed", EnvCategory.SECURITY,
           "Content-Security-Policy strictness: 'relaxed' (default — allows "
           "unsafe-inline/unsafe-eval and the jsdelivr origin so Mermaid/Vega "
           "CDN diagrams render) or 'strict' (drops unsafe-eval and pins "
           "jsdelivr to specific script paths; Vega expression-eval diagrams "
           "will not render in this mode)."),
    EnvVar("ZIYA_CHROMIUM_NO_SANDBOX", bool, False, EnvCategory.SECURITY,
           "Launch the headless diagram-rendering Chromium with --no-sandbox. "
           "OFF by default — the Chromium sandbox is the primary defense "
           "against renderer-process exploits when rendering attacker-"
           "influenced SVG/HTML. Enable only in environments where the "
           "sandbox cannot run (e.g. running as root in a container)."),

    # ── Logging / Debug ───────────────────────────────────────────────────
    EnvVar("ZIYA_LOG_LEVEL", str, "INFO", EnvCategory.LOGGING,
           "Python log level: DEBUG, INFO, WARNING, ERROR."),
    EnvVar("ZIYA_DEBUG_PROMPTS", bool, False, EnvCategory.LOGGING,
           "Log full prompt assembly details to the console."),
    EnvVar("ZIYA_DEBUG_CHUNKS", bool, False, EnvCategory.LOGGING,
           "Log raw streaming chunk data for debugging."),
    EnvVar("ZIYA_DISABLE_PROMPT_CACHE", bool, False, EnvCategory.LOGGING,
           "Disable Bedrock prompt caching (for debugging/testing)."),
    EnvVar("ZIYA_DISABLE_THINKING_PASSBACK", bool, False, EnvCategory.LOGGING,
           "Stop echoing signed extended-thinking blocks back inside a tool "
           "chain.  Passback keeps the model's reasoning across tool "
           "round-trips instead of forcing it to re-derive the plan each "
           "iteration; disable it to isolate a provider or gateway that "
           "rejects round-tripped thinking blocks."),
    EnvVar("ZIYA_DUMP_REQUEST_PARTS", str, None, EnvCategory.LOGGING,
           "Directory to dump the assembled system prompt, tool schemas and "
           "request params on the first request, for offline reproduction."),
    EnvVar("ZIYA_FLIGHT_RECORDER", bool, True, EnvCategory.LOGGING,
           "Browser flight recorder: pages keep a small rolling trail in "
           "localStorage so a page that dies without running JavaScript is "
           "reported on the next load (getCrashLog() and "
           "~/.ziya/state/client_crashes.jsonl).  Set false to stop pages "
           "sampling and the server storing reports."),

    # ── Internal (not user-facing) ────────────────────────────────────────
    EnvVar("ZIYA_AUTH_CHECKED", str, None, EnvCategory.INTERNAL,
           "Flag: auth was attempted during startup.", user_facing=False),
    EnvVar("ZIYA_PARENT_AUTH_COMPLETE", str, None, EnvCategory.INTERNAL,
           "Flag: parent process completed auth successfully.", user_facing=False),
    EnvVar("ZIYA_SKIP_INIT", str, None, EnvCategory.INTERNAL,
           "Flag: skip model init (set after startup auth).", user_facing=False),
    EnvVar("ZIYA_LOAD_INTERNAL_PLUGINS", str, None, EnvCategory.INTERNAL,
           "Load internal/enterprise plugins.", user_facing=False),
    EnvVar("ZIYA_DISABLE_AUTO_UPDATE", bool, False, EnvCategory.INTERNAL,
           "Disable automatic pip/pipx upgrade check.", user_facing=False),
    EnvVar("ZIYA_PROJECT_ID", str, None, EnvCategory.INTERNAL,
           "Current project ID (set by middleware/context).", user_facing=False),
    EnvVar("ZIYA_SCAN_TIMEOUT", int, 120, EnvCategory.INTERNAL,
           "Seconds a folder scan may go without progress before it stops; it always stops at twice this.", user_facing=True),
    EnvVar("ZIYA_MAX_DEPTH", int, 15, EnvCategory.INTERNAL,
           "Maximum depth for folder tree traversal.",
           cli_flag="--max-depth", user_facing=True),
    EnvVar("ZIYA_SYMLINK_HOPS", int, 1, EnvCategory.INTERNAL,
           "Maximum symlink hops during directory traversal.", user_facing=False),
    EnvVar("ZIYA_GITIGNORE_TIMEOUT", float, 60, EnvCategory.INTERNAL,
           "Timeout (seconds) for .gitignore parsing.", user_facing=False),
    EnvVar("ZIYA_FILE_LIST_TIMEOUT", float, 120, EnvCategory.INTERNAL,
           "Timeout (seconds) for generating file listings.", user_facing=False),
    EnvVar("ZIYA_ESTIMATE_TIMEOUT", float, 15, EnvCategory.INTERNAL,
           "Timeout (seconds) for token estimate calculations.", user_facing=False),
    EnvVar("ZIYA_EXPLICIT_ROOT", str, None, EnvCategory.INTERNAL,
           "Flag: project root was explicitly set by --root, not auto-detected.",
           user_facing=False),
    EnvVar("ZIYA_VERSION", str, None, EnvCategory.INTERNAL,
           "Version override set by launcher wrapper scripts.", user_facing=False),
    EnvVar("ZIYA_MEMORY_EVAL_MODEL", str, None, EnvCategory.INTERNAL,
           "Model override for memory evaluation/extraction.", user_facing=False),
    EnvVar("ZIYA_INCLUDE_INTERNAL_REGISTRIES", bool, False, EnvCategory.INTERNAL,
           "Include internal MCP registry sources.", user_facing=False),
    EnvVar("ZIYA_CANARY", str, None, EnvCategory.INTERNAL,
           "Canary token for deployment verification.", user_facing=False),
    EnvVar("ZIYA_ENCRYPTION_KEY_RAW", str, None, EnvCategory.INTERNAL,
           "Raw encryption key before derivation (internal).", user_facing=False),

    # ── Declared 2026-12-04 ───────────────────────────────────────────────
    # Read with os.environ in app/ but never declared here, which
    # tests/test_env_registry.py refuses.  Types and defaults are the ones
    # the reading code applies.

    # Switches that are on unless set to 0 / false / off / no.
    EnvVar("ZIYA_AUTO_HANDOFF", bool, True, EnvCategory.FEATURES,
           "Automatic handoff to a continuation conversation "
           "(app/utils/auto_handoff.py). Set 0 to turn off."),
    EnvVar("ZIYA_OVERFLOW_RECOVERY", bool, True, EnvCategory.FEATURES,
           "Recover a turn that overflowed the context window by removing "
           "the most recent tool results and resending "
           "(app/utils/overflow_resend.py). Set 0 to turn off."),
    EnvVar("ZIYA_OVERFLOW_TOOL_MOVE", bool, True, EnvCategory.FEATURES,
           "On context overflow, move tool definitions out of the request "
           "to be loaded on demand (app/utils/overflow_tool_move.py). Set 0 "
           "to turn off."),
    EnvVar("ZIYA_SPAWN_SUPERVISOR", bool, True, EnvCategory.FEATURES,
           "Follow up on chat_spawn children: restart, remind, and resume "
           "the parent (app/utils/spawn_supervisor.py). Set 0 to turn off."),
    EnvVar("ZIYA_RESUME_RUNS_AFTER_RESTART", bool, True, EnvCategory.FEATURES,
           "Resume Task Card runs a server restart held, at the block they "
           "stopped in (app/agents/task_run_restart_resume.py). Set 0 to "
           "turn off."),
    EnvVar("ZIYA_HOOKS", bool, True, EnvCategory.FEATURES,
           "Run configured lifecycle hooks (app/utils/lifecycle_hooks.py). "
           "Set 0 to turn off."),
    EnvVar("ZIYA_TOOL_GATING", bool, True, EnvCategory.MCP,
           "Offer some builtin tool categories only when the session needs "
           "them (app/utils/tool_gating.py). Set 0 to offer all."),
    EnvVar("ZIYA_TOOL_PRESTART", bool, True, EnvCategory.MCP,
           "Start a tool call before the model finishes the turn that "
           "issued it (app/utils/tool_prestart.py). Set 0 to turn off."),
    EnvVar("ZIYA_NATIVE_DRAG", bool, True, EnvCategory.FEATURES,
           "Spawn the macOS native drag helper. Set 0 to not spawn it."),

    # Switches that are off unless set.
    EnvVar("ZIYA_DISABLE_CHAT_SEARCH_INDEX", bool, False, EnvCategory.FEATURES,
           "Do not use the chat search index (app/utils/chat_search_index.py)."),
    EnvVar("ZIYA_DISABLE_TOOL_HISTORY_REWRITE", bool, False, EnvCategory.LOGGING,
           "Replay rendered tool-result blocks in assistant history verbatim "
           "instead of rewriting them into envelopes. Diagnostic only."),
    EnvVar("ZIYA_LOG_SYNC", bool, False, EnvCategory.LOGGING,
           "Write server log lines in the calling thread instead of from "
           "the log-writer thread."),
    EnvVar("ZIYA_DEBUG_LOOP", bool, False, EnvCategory.LOGGING,
           "Put the event loop in asyncio debug mode (only the value 1)."),
    EnvVar("ZIYA_DEBUG_LOOP_THRESHOLD", float, 0.5, EnvCategory.LOGGING,
           "Seconds a callback may run before ZIYA_DEBUG_LOOP reports it."),
    EnvVar("ZIYA_STALL_DUMP", float, None, EnvCategory.LOGGING,
           "Seconds the event loop or the to_thread executor may be stuck "
           "before every thread's stack is logged. Unset: off."),
    EnvVar("ZIYA_AUDIT_CONTEXT_SNAPSHOT", bool, False, EnvCategory.SECURITY,
           "Add a co-presence context snapshot to each MCP tool audit entry. "
           "When set, overrides the plugin policy."),
    EnvVar("ZIYA_ALLOW_PERSISTENT_YOLO", bool, False, EnvCategory.SECURITY,
           "Allow YOLO_MODE=true to be persisted in the shell configuration; "
           "otherwise it is refused and YOLO stays off across restarts."),
    EnvVar("ZIYA_RESET_BEDROCK_RETENTION", bool, False, EnvCategory.AWS,
           "Reset the Bedrock account-wide data retention mode to inherit "
           "at startup when the selected model needs none (only the value 1)."),
    EnvVar("ZIYA_SKIP_CARD_VALIDATION", bool, False, EnvCategory.INTERNAL,
           "Launch a Task Card without running the launch validator.",
           user_facing=False),

    # Size and count limits.
    EnvVar("ZIYA_MAX_FILE_READ_BYTES", int, 16 * 1024 * 1024, EnvCategory.SECURITY,
           "Most bytes file_read takes from one file."),
    EnvVar("ZIYA_MAX_HTTP_RESPONSE_BYTES", int, 16 * 1024 * 1024, EnvCategory.SECURITY,
           "Most bytes read from one HTTP response (app/utils/http_bounded.py)."),
    EnvVar("ZIYA_MAX_SHELL_OUTPUT_BYTES", int, 512 * 1024, EnvCategory.SECURITY,
           "Most output bytes kept from one shell command."),
    EnvVar("ZIYA_MAX_DOCUMENT_DISK_BYTES", int, 200 * 1024 * 1024, EnvCategory.SECURITY,
           "Largest document file the extractor opens."),
    EnvVar("ZIYA_MAX_ZIP_UNCOMPRESSED_BYTES", int, 1024 * 1024 * 1024, EnvCategory.SECURITY,
           "Largest total uncompressed size of a zip-container document "
           "(docx, xlsx, pptx) the extractor opens."),
    EnvVar("ZIYA_MAX_ZIP_COMPRESSION_RATIO", int, 200, EnvCategory.SECURITY,
           "Largest compression ratio of a zip-container document the "
           "extractor opens."),
    EnvVar("ZIYA_SHELL_MAX_CONCURRENT", int, 8, EnvCategory.MCP,
           "Shell commands the shell server runs at once."),
    EnvVar("ZIYA_SPAWN_MAX_RUNNING", int, None, EnvCategory.MCP,
           "Spawned child turns that may run at once under one lineage "
           "root. A positive integer replaces both built-in defaults."),
    EnvVar("ZIYA_TOOL_RESULT_MAX_BYTES", int, 8 * 1024 * 1024, EnvCategory.MCP,
           "Largest retained tool result, as UTF-8 bytes of its text. A "
           "longer result keeps its head. 0 or less means no limit."),
    EnvVar("ZIYA_TOOL_RESULTS_OWNER_MAX_BYTES", int, 256 * 1024 * 1024, EnvCategory.MCP,
           "Retained tool results one conversation, run or CLI session may "
           "hold; its oldest are evicted first. 0 or less means no limit."),
    EnvVar("ZIYA_TOOL_RESULTS_STORE_MAX_BYTES", int, 2 * 1024 * 1024 * 1024, EnvCategory.MCP,
           "Size of ~/.ziya/tool_results; the periodic sweep evicts the "
           "oldest results first. 0 or less means no limit."),
    EnvVar("ZIYA_JOBS_MAX_RUNNING", int, 64, EnvCategory.MCP,
           "Managed jobs (job_start) that may run at once on this server, "
           "over every project, conversation and Task Card run."),
    EnvVar("ZIYA_JOBS_MAX_PER_OWNER", int, 8, EnvCategory.MCP,
           "Managed jobs (job_start) one conversation, or one Task block of "
           "a run, may have running at once. ZIYA_JOBS_MAX_RUNNING still "
           "applies on top."),
    EnvVar("ZIYA_JOBS_RETAIN_DAYS", int, 30, EnvCategory.MCP,
           "Days a finished managed job's directory (.ziya/jobs/<job_id>) is "
           "kept before the periodic sweep removes it, unless the evidence "
           "ledger cites it. 0 turns automatic expiry off."),
    EnvVar("ZIYA_ZIP_MAX_TOTAL_CHARS", int, 200000, EnvCategory.MCP,
           "Most text taken from one ZIP or tar archive, over all its "
           "members."),
    EnvVar("ZIYA_ZIP_MAX_MEMBER_CHARS", int, 60000, EnvCategory.MCP,
           "Most text taken from one member of a ZIP or tar archive."),
    EnvVar("ZIYA_ZIP_MAX_LISTED_ENTRIES", int, 1000, EnvCategory.MCP,
           "Members of a ZIP or tar archive named in its listing; the rest "
           "are counted."),
    EnvVar("ZIYA_ZIP_MAX_NESTED_DOC_BYTES", int, 25 * 1024 * 1024, EnvCategory.MCP,
           "Largest document inside a ZIP or tar archive (PDF, Office file) "
           "that is extracted rather than only listed."),
    EnvVar("ZIYA_TASK_MAX_CONCURRENCY", int, None, EnvCategory.MCP,
           "Concurrency of a Repeat block that sets none. 0 or less means "
           "unbounded. Unset: the built-in default."),
    EnvVar("ZIYA_TASK_MAX_CONSECUTIVE_TOOL_FAILURES", int, 12, EnvCategory.MCP,
           "Consecutive failed tool calls after which a Task block stops."),
    EnvVar("ZIYA_TASK_IMPROVE_RUN_MAX", int, 10, EnvCategory.MCP,
           "Run-wide ceiling on self-improvement card edits across every "
           "improving level of one task run."),
    EnvVar("ZIYA_TASK_INFRA_GATE_RATIO", float, 0.34, EnvCategory.MCP,
           "Ratio used by the Task Card infrastructure-failure gate "
           "(app/utils/infra_gate.py)."),
    EnvVar("ZIYA_HANDOFF_NUDGE_RATIO", float, 0.9, EnvCategory.FEATURES,
           "Share of the context window at which the model is told to "
           "start a handoff draft (app/utils/handoff_prelude.py)."),

    # Rendering and export.
    EnvVar("ZIYA_HTML_EXPORT_MODE", str, "auto", EnvCategory.FEATURES,
           "HTML export mode: 'route', 'python' or 'auto' (route when "
           "Playwright is importable, else python)."),
    EnvVar("ZIYA_LATEX_EXTRA_TEXINPUTS", str, "", EnvCategory.PATHS,
           "Extra TeX input directories for the LaTeX renderer, separated "
           "by the path separator; searched first."),
    EnvVar("ZIYA_SHADOW_TINT", str, "#1a2230", EnvCategory.FEATURES,
           "Terminal background tint of a `ziya shadow` session being observed."),
    EnvVar("ZIYA_SHADOW_TINT_CONTROL", str, "#2a2010", EnvCategory.FEATURES,
           "Terminal background tint of a `ziya shadow` session under control."),
    EnvVar("ZIYA_SHADOW_CURSOR_CONTROL", str, "#e0a020", EnvCategory.FEATURES,
           "Cursor colour of a `ziya shadow` session under control."),

    # Paths for the approval tooling, and startup plumbing.
    EnvVar("ZIYA_APPROVE_CONFIG", str, None, EnvCategory.INTERNAL,
           "Path of the configuration file ziya-approve reads, replacing "
           "the default location.", user_facing=False),
    EnvVar("ZIYA_APPROVE_PRIVKEY", str, None, EnvCategory.INTERNAL,
           "Path of the private key that signs scope approvals, replacing "
           "the default location.", user_facing=False),
    EnvVar("ZIYA_APPROVE_PROJECTS_DIR", str, None, EnvCategory.INTERNAL,
           "Projects directory ziya-approve reads task cards from, "
           "replacing the invoking user's Ziya home.", user_facing=False),
    EnvVar("ZIYA_SCOPE_APPROVALS_DIR", str, None, EnvCategory.INTERNAL,
           "Directory holding scope approvals, replacing the default "
           "location.", user_facing=False),
    EnvVar("ZIYA_AWS_REGION", str, None, EnvCategory.INTERNAL,
           "The --region given on the command line, kept so a model reset "
           "restores it to AWS_REGION.", user_facing=False),
]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

REGISTRY: Dict[str, EnvVar] = {v.name: v for v in _VARS}


def ziya_env(name: str, default: Any = ...) -> Any:
    """Read a ZIYA_* env var with type coercion from the registry.

    Args:
        name: The environment variable name (must start with ``ZIYA_``).
        default: Override the registry default.  Pass ``...`` (the sentinel)
                 to use the registry's declared default.

    Returns:
        The coerced value, or *default* when unset.

    Raises:
        KeyError: If *name* is not declared in the registry.
    """
    spec = REGISTRY.get(name)
    if spec is None:
        raise KeyError(
            f"Environment variable '{name}' is not declared in "
            f"app.config.env_registry.  Add it to _VARS before use."
        )

    raw = os.environ.get(name)
    fallback = spec.default if default is ... else default

    if raw is None:
        return fallback

    if spec.type is bool:
        return raw.strip().lower() in ("true", "1", "yes")
    if spec.type is int:
        try:
            return int(raw)
        except (ValueError, TypeError):
            return fallback
    if spec.type is float:
        try:
            return float(raw)
        except (ValueError, TypeError):
            return fallback
    return raw


def get_user_facing_vars() -> List[EnvVar]:
    """Return only user-facing env vars (for docs and --info)."""
    return [v for v in _VARS if v.user_facing]


def get_vars_by_category(category: EnvCategory) -> List[EnvVar]:
    """Return all vars in a given category."""
    return [v for v in _VARS if v.category == category]
