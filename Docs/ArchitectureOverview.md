## Frontend Background Stability

When the browser tab is hidden (e.g., screen locked, other tab focused), the
frontend suspends or throttles all background activity to prevent crashes:

| Background process | Guard |
|---|---|
| Server health polling (`ServerStatusContext`) | Skips when `document.hidden` |
| Conversation sync (`syncWithServer`, 30s) | Skips when `document.hidden` |
| Delegate status polling (`useDelegatePolling`, 3s) | Skips when `document.hidden` |
| Folder scan progress polling | Skips when `document.hidden` |
| Conversation GC (5min) | Skips when `document.hidden` |
| Delegate WebSocket streaming | Drops messages when `document.hidden` |
| MarkdownRenderer MutationObserver | Disconnects when `document.hidden` |

Additional resource management:
- **Singleton event listener pattern** — MathRenderer LaTeX copy handlers and
  MarkdownRenderer throttle-button observers use module-level singletons
  instead of per-instance `document.addEventListener` calls.  Each component
  instance registers/unregisters via a lightweight registry; a single document
  listener delegates to the relevant instance.  Keeps listener count O(1)
  instead of O(N messages × M math expressions).
- **ResizeObserver feedback prevention** — Vega-Lite chart ResizeObservers use
  `requestAnimationFrame` throttling and a single-instance guard to prevent
  the DOM-mutation→observation→DOM-mutation feedback loop.
- **Derived state via useMemo** — `currentMessages` is computed synchronously
  during render via `useMemo` with a ref-based previous-value comparison,
  not via `useEffect` + `setState`.  The latter creates a render loop because
  every `setState` triggers a new commit which re-runs the effect.
- **Save queue coalescing** — `queueSave` serializes IndexedDB writes via a
  promise chain; only changed conversations are synced to the server.
- **State updater purity** — `setConversations` updaters avoid side-effect
  logging that would allocate objects proportional to total conversation count.

---

## Project Startup Performance

On page load or browser refresh, Ziya restores the most recently used project
rather than always falling back to the server's working directory:

1. **localStorage fast-path** — The frontend stores the last-used project ID
   in `ZIYA_LAST_PROJECT_ID`. On init it fetches `/projects/{id}` directly
   (a single file read) instead of the slower `/projects/current` path scan.
2. **`/projects/last-accessed` fallback** — When localStorage is empty (first
   visit, cleared storage), the frontend calls this endpoint which returns
   the most recently touched project across all projects. Only if no projects
   exist at all does it create one for the current working directory, and not
   when that directory is the home directory, a filesystem root or a parent of
   the home directory: it then answers 404, and the first-run dialog asks the
   user where the project should be.
3. **Path index** — `ProjectStorage` maintains a `_path_index.json` mapping
   normalized paths to project IDs. This makes `get_by_path()` O(1) instead
   of scanning every project directory. The index auto-rebuilds on cache miss.
4. **Parallel loading** — The project list loads in the background while the
   current project is already set, so the UI is interactive sooner.
5. **Lazy chunks at high fetch priority** — `craco.config.js` sets webpack's
   `dynamicImportFetchPriority: 'high'`. A lazy chunk is loaded with a script
   tag, which the browser sends at low priority, and it was not started
   while the page's slow calls were in flight. During a folder scan those
   calls are slow, so the diagram renderer chunk, and with it every diagram,
   waited on calls it does not depend on. High-priority chunks take the next
   free connection instead.

---

# Ziya Architecture Overview

Ziya is a local-first AI coding assistant that streams responses from large language models (LLMs) directly to your browser. All conversation data stays on your machine; the only outbound traffic is to the LLM API you configure (AWS Bedrock or Google Gemini).

---

## High-Level Components

```
Browser (React SPA)
    │  SSE / WebSocket / REST
    ▼
FastAPI Server  (app/server.py)
    │
    ├─ StreamingToolExecutor  ─────────────────► AWS Bedrock (Claude, Nova, etc.)
    │   (app/streaming_tool_executor.py)          via invoke_model_with_response_stream
    │
    ├─ MCP Manager  ───────────────────────────► External MCP Servers (stdio subprocess)
    │   (app/mcp/manager.py)
    │                  └───────────────────────► Remote MCP Servers (StreamableHTTP / SSE)
    │
    ├─ Builtin Tools  (app/mcp/tools/)
    │   ├─ file_read / file_write / file_list
    │   ├─ nova_web_search  ────────────────────► AWS Bedrock (Nova converse API)
    │   └─ architecture shapes / diagram tools
    │   └─ memory_search / memory_save / memory_propose  (~/.ziya/memory/)
    │
    ├─ Plugin System  (app/plugins/)
    │   ├─ AuthProvider
    │   ├─ ConfigProvider  (+ endpoint restrictions)
    │   ├─ ServiceModelProvider
    │   ├─ DataRetentionProvider
    │   ├─ ShellConfigProvider
    │   └─ FormatterProvider
    │
    └─ Local Storage  (~/.ziya/)
        ├─ projects/         (contexts, skills, settings per project)
        ├─ memory/           (persistent structured memory across sessions)
        └─ models.json       (optional user model allowlist)
```

Conversations are stored in the browser's IndexedDB, not on the server filesystem.

---

## Request Flow (Chat)

1. User types a message in the browser.
2. `POST /api/chat` receives the request with `question`, `messages`, `files`, `conversation_id`, and `project_root`.
3. `stream_chunks()` builds the full message context (system prompt + codebase files + chat history) via `build_messages_for_streaming()` and the precision prompt system.
4. `StreamingToolExecutor.stream_with_tools()` sends the request to Bedrock via `invoke_model_with_response_stream`. The system prompt uses `cache_control: ephemeral` for prompt caching to reduce cost on multi-turn conversations.
5. The model streams back text chunks and tool-use blocks.
6. Tool calls are executed immediately: builtin tools run in-process, MCP server tools are dispatched via `MCPManager.call_tool()`.
7. Tool results are appended to the conversation as `tool_result` blocks; the model continues generating.
8. Text chunks are forwarded to the browser as SSE events (`data: {"content": "..."}`) throughout.
9. When the model sends a `message_stop` event, `data: {"done": true}` is sent and the browser persists the conversation to IndexedDB.

### The turn loop

Steps 4 to 7 are one turn of the model/tool loop. `stream_with_tools` hands the turn to `run_turn` (`app/agents/turn_loop/loop.py`), which calls one phase function per step and repeats until the model is done:

| Phase module | What it does |
|---|---|
| `begin.py` | feedback inbox, tool set, conversation and system prompt |
| `iteration.py` | per-iteration gates and notices, provider configuration, the open stream |
| `stream.py`, `stream_tool_call.py`, `stream_error.py` | reads the model call's events, one handler per kind: text and thinking, tool calls, provider errors |
| `tools.py` | runs the queued tool calls as a batch |
| `accounting.py` | token usage; the assistant turn and tool results for the next call |
| `outcome.py` | go round again, wait for diffs to be applied, continue a cut-off reply, or end |
| `recovery.py` | a model call that raised: context overflow, transient errors, lapsed credentials |
| `end.py` | undelivered feedback and the turn's records |

The phases share one `TurnState` (`state.py`). The executor still owns the provider, the model configuration and the helper methods the phases call. See `design/stream-loop-decomposition.md`.

### Stream Resilience

Long-running streams (especially during tool execution) are protected against idle-connection drops by a server-side **SSE keepalive** that emits comment pings (`: keepalive`) every 15 seconds when no data is flowing. On the browser side, the streaming session acquires a **Web Lock** (`navigator.locks`) to signal the browser that the tab is performing important work, preventing it from freezing the page when the screen saver activates or the user switches away. If a stream is still interrupted (e.g. OS-level sleep), the frontend detects whether the tab was hidden at the time and provides a more specific recovery message.

Additionally, streaming sessions acquire a **Screen Wake Lock** (`navigator.wakeLock`) that prevents the display from dimming and the OS from entering sleep mode while a response is being generated. This stops the OS power manager from suspending the network stack — the primary cause of "Stream interrupted" errors during screensaver or lid-close events. The Wake Lock auto-releases when the tab becomes hidden (e.g. screensaver overlay) and is automatically re-acquired when the tab returns to the foreground.

### Provider refusals

A provider's safety classifier can decline a request or stop a response part-way (`stop_reason: refusal`, with a category such as `cyber`). The executor ends the turn with an error chunk that carries a **refusal record** (`app/utils/refusal_details.py`): where in the response it landed (before any output, while reasoning, mid-answer, mid-tool-call), how long the response had streamed, the tokens and the provider's billing rule, what the request held and what was new in it since the last accepted request, the request id, and what can be done. The chat renders the record as a card, with the reasoning that streamed before the stop; the CLI and task runs print its plain summary.

Only a refusal with no category, or `reasoning_extraction`, is retried automatically (with less context), and only when nothing had streamed. Once output has started the turn ends: tool calls written before the stop are not run and the partial text is not continued. See `design/refusal-diagnostics.md`.

---

## Model Abstraction

`ModelManager` (`app/agents/models.py`) is the single source of truth for model selection, configuration, and the boto3 client lifecycle. All model streaming uses `StreamingToolExecutor` directly — the legacy LangServe routing layer has been removed.

Model definitions live in `app/config/models_config.py` as nested dicts.
The provider factory (`app/providers/factory.py`) routes each model to its
backend-specific provider:

| Model family | Provider | API used |
|---|---|---|
| Claude (Sonnet, Opus, Haiku) | `BedrockProvider` | `invoke_model_with_response_stream` (Anthropic body format) |
| DeepSeek, Qwen, Kimi, MiniMax, GLM, OpenAI-GPT (on Bedrock) | `OpenAIBedrockProvider` | `invoke_model_with_response_stream` (OpenAI Chat Completions body format) |
| Nova (Micro, Lite, Pro, Premier) | `NovaBedrockProvider` | `converse_stream` (Converse API format) |
| Anthropic Direct | `AnthropicDirectProvider` | Anthropic Messages API |
| OpenAI / OpenRouter | `OpenAIDirectProvider` | OpenAI Chat Completions API |

Model definitions live in `app/config/models_config.py` as nested dicts:

```
MODEL_CONFIGS[endpoint][model_alias] → { model_id, family, token_limit, ... }
```

The config hierarchy is: `GLOBAL_MODEL_DEFAULTS` → `ENDPOINT_DEFAULTS` → `MODEL_FAMILIES` → `MODEL_CONFIGS` (most specific wins).

Users can extend or filter these via `~/.ziya/models.json` (see `Enterprise.md`).

The active model is set by `ZIYA_MODEL` and `ZIYA_ENDPOINT` environment variables (or `--model` and `--endpoint` CLI flags), and can be changed at runtime via `POST /api/set-model`.

---

## Plugin System

See `Enterprise.md` for the full plugin reference.

The plugin system is a lightweight registry of provider objects loaded at startup. No monkey-patching, no import hooks — just lists of objects the server queries at the right moments. Enterprise deployments add providers; community deployments use the defaults.

Providers are loaded when `ZIYA_LOAD_INTERNAL_PLUGINS=1` is set. The system looks for `plugins` or `internal.plugins` on the Python path and calls `register()`.

---

## Environment Setup

Both entry points (web server via `app/main.py` and CLI via `app/cli.py`) share a single `setup_environment()` function in `app/config/environment.py`. This function translates parsed CLI arguments into environment variables for:

* Root directory and file inclusion/exclusion
* AWS profile, region (with model-specific defaults from `MODEL_DEFAULT_REGIONS`)
* Endpoint + model validation and auto-detection
* Model parameter flags (temperature, top_p, top_k, etc.)
* Templates directory

Each entry point adds its own extras after calling the shared function:

* **Server** (`main.py`): AST, MCP enablement, ephemeral mode, max_depth
* **CLI** (`cli.py`): Debug logging, logger reconfiguration for chat mode

---

## Service Models

Service models are small specialized models that augment the primary model by backing specific tools. The first instance is Nova Web Grounding:

- The primary model (Claude) sees `nova_web_search` in its tool list
- When Claude calls it, `NovaWebSearchTool` invokes `GroundingService.query()`
- `GroundingService` calls Nova 2 Lite via the Bedrock **Converse** API (not `invoke_model`) with `systemTool: nova_grounding`
- Nova returns text interleaved with `citationsContent` blocks
- The tool formats these into text + numbered source references and returns them to Claude

This is a general pattern — future service models could provide code execution, knowledge base retrieval, or other specialized capabilities, each backed by a different small model.

---

## MCP Tool Execution

External tools are managed by `MCPManager` (`app/mcp/manager.py`), which maintains connections to MCP servers via two transport modes:

- **stdio** — Local servers are spawned as subprocesses. MCPClient manages JSON-RPC over stdin/stdout directly.
- **Remote HTTPS** — Servers with a `"url"` config use the official MCP SDK (`mcp.client.session.ClientSession`) over StreamableHTTP or SSE transports. The SDK session is kept alive via an `AsyncExitStack` for the lifetime of the connection.

For remote servers, authentication is handled via OAuth bearer tokens (`Authorization: Bearer <token>` header) configured in `mcp_config.json`.

Builtin tools (`app/mcp/tools/`) run directly in the server process without subprocesses. They follow the same `BaseMCPTool` interface and are registered via `builtin_tools.py`.

### Tool Payload Cost ("tool tax")

Every tool definition (name, description, JSON schema) is re-sent to the model on every request, so the tool set is a fixed per-turn token cost. Two passes keep it down:

1. **Schema compaction** (`app/utils/tool_schema_compact.py`) — applied once where `DirectMCPTool` / `SecureMCPTool` publish `metadata["input_schema"]`, which every provider converter reads. Strips what Pydantic emits but no model needs: per-property `title`, the root `title`/`$schema`, the `anyOf: [X, null]` + `default: null` wrapper on Optional fields (collapsed to `X`), and, for builtins, the root `description` that merely echoes the class docstring. `type`, `required`, `enum`, `properties`, property descriptions and non-null defaults are preserved exactly, so grammar-constrained local servers see the same contract. ~16% of the builtin payload.

2. **Session-signal gating** (`app/utils/tool_gating.py`) — in `StreamingToolExecutor._load_and_prepare_tools`, a builtin category that cannot succeed in the current request is dropped from the payload. Today that is exactly one category: `task_artifacts` outside a Task Card run (no artifact collector open — `emit_artifact`'s own description says it is only available inside one). A Task block's explicit `scope.tools` and the always-available floor (`task_tool_floor.py`) are never gated. `ZIYA_TOOL_GATING=0` restores the send-everything behaviour.

   **Why only one gate.** The tool list is the *first* segment of the provider request prefix (tools → system → messages), and every prompt-cache breakpoint — system prompt, history, files — is downstream of it. Any change to the tool set therefore misses the entire cache for that turn, not just a segment. So a gate is only acceptable when its signal cannot change within a conversation. `in_task_run` qualifies (a collector is open for a whole run or not at all). Gates for `shadow` (a live `ziya shadow` session) and `pdf_rag` (a PDF indexed or mentioned) were built and then withdrawn: either can appear at any turn, and a user who positions files last in the prompt precisely so that adding a file costs only the file segment would instead pay for a full re-read of the conversation. The tokens saved (~1.6k) do not justify that. Their signal detectors remain in the module, along with per-conversation gate hysteresis (an opened gate never closes again in-process), so a future per-model tool profile can re-enable them for a small local model that would rather have the tokens than the cache.

Measured on the 42 default builtins: ~13.1k tokens raw → ~11.0k compacted → ~10.1k compacted + gated (plain chat, 40 tools). Further reduction has to come from description prose (now ~55% of the payload) and per-model tool profiles, not from more gating.

### Tool Result Security

Every tool result is cryptographically signed (HMAC-SHA256) by `MCPClient` before being returned. The streaming executor verifies the signature before displaying the result to the user or feeding it back to the model. Unverified results are rejected with a corrective error message.

### Tool Guard (ATC Mitigations)

`app/mcp/tool_guard.py` provides three security layers for external MCP servers:

1. **Tool poisoning scanner** — Scans tool descriptions for prompt-injection patterns (13 regex patterns covering instruction override, system tag injection, bypass attempts, hidden comments). Runs at connect time for all non-builtin servers.

2. **Tool shadowing prevention** — During tool enumeration, built-in tool names are registered first. External tools that collide with built-in names are silently dropped (with a warning log). Built-in implementations always win.

3. **Rug-pull fingerprinting** — Tool definitions are hashed (SHA-256) on each connection. On reconnection, changes to the fingerprint trigger a security warning, detecting possible post-install tool definition mutations.

### Tool Result Sanitization

Tool results are sanitized before entering conversation context to prevent
context-window exhaustion from metadata bloat.  The sanitizer
(`app/utils/tool_result_sanitizer.py`) runs on every tool result and applies
transforms in order:

1. **Plugin filters** — `ToolResultFilterProvider` plugins are called first, in priority order.  This is the extension point for site-specific cleanup (e.g. stripping Quip `sectionId` HTML comments in enterprise deployments).  Each filter receives the output of the previous one.
2. **Base64 blob replacement** — Long base64 strings are detected.  PDFs are decoded and text-extracted via `document_extractor.py` (pdfplumber/pypdf).  ZIP-based Office documents (DOCX, XLSX, PPTX) are identified by inspecting the ZIP contents and extracted with the appropriate library (python-docx, openpyxl/pandas, python-pptx).  Legacy OLE2 documents (.xls, .doc) are also detected.  Other binary blobs are replaced with size placeholders.  The replacement is skipped for tools whose output the model asked for directly (`run_shell_command`, `shadow_send`/`shadow_read`/`shadow_wait`, `job_read`/`job_wait`, `file_read`), so `base64 -w0 file` shows the encoded text rather than a placeholder.
3. **Size cap** — Results exceeding `TOOL_RESULT_MAX_CHARS` (default 100K, configurable via env var) are truncated with a note.

The sanitizer runs at the point where `result_text` is determined in the streaming tool executor, before the result enters both the user display path and the model conversation context.

See `Enterprise.md` for registering custom `ToolResultFilterProvider` plugins.

### Tool Results in Replayed History

Tool results survive a turn only as text inside the assistant message the
frontend persisted — the four-backtick `tool:NAME|header|syntax` fence (or,
for search-type tools, a `TOOL_BLOCK_START` HTML comment carrying JSON) that
`MarkdownRenderer` turns into the collapsible tool widget.  That encoding
exists for the renderer, not the model.  Replayed verbatim, turn after
turn, it accumulates into dozens of in-context examples of "what my output
looks like after a tool call", and late in long conversations the model
starts *writing* that format instead of calling the tool.

`app/utils/tool_history_rewrite.py` runs on assistant history in
`build_messages_for_streaming` (the choke point shared by web, CLI and
delegates) and rewrites each block into the same `‹tool_result trust=…
tool=… label=…›` envelope the live path uses.  Bodies are kept whole — the
model's recall of earlier output is deliberately not traded for tokens —
and the search JSON is unpacked to its summary and result text.  The
rewrite is a pure function of each message, so cached history prefixes
stay stable.  Kill switch: `ZIYA_DISABLE_TOOL_HISTORY_REWRITE=1`.

Two replay-time reductions sit on top of the re-encoding, both leaving the
record untouched.  *Redundant-body elision* (on by default) drops a body
that is provably still in view further down — contained in a later read of
the same file, or an identical body recurring.  *Tributary fold* (on by
default, `contextManagement.fold_tributaries`) replays a multi-call turn
that ends in prose as its pre-hunt prose, a placeholder listing the calls,
and its final prose, once two further human turns exist: the calls,
results and the interim narration between them are the "tributary", the
final prose is the reward the user asked for.  The fold is gated on
context pressure (`contextManagement.fold_pressure_ratio`, default 0.92):
nothing folds until the conversation's unfolded replay reaches that
fraction of the context limit — below pressure a fold only removes
verbatim text the model still had in view — and then the oldest eligible
turns fold first, until the projected size is under the limit minus a
7% hysteresis band (so, by default, down to 85%).  The gate adds back what the previous turn's folds
saved, so a fold never lowers the pressure that caused it and the folded
set only grows; unknown pressure (first turn after a restart) folds
nothing.  The placeholder carries a
content-addressed `tb-…` handle and only absolute counts, so it folds once
and its bytes never change again.  Folds are planned before elisions so a
body inside a folded span is never used as the stand-in for an earlier
one.  The model recovers a folded span with `recall_tributary(handle,
mode=full|commands|results, grep=, max_chars=)`
(`app/utils/tributary_recall.py`, tool in the `chat_history` category),
which re-reads the conversation's own record — a since-muted message still
resolves, a handle from another conversation does not.  Each run of muted
messages leaves a short note on the replayed message before it, giving the
record indices for `chat_read` and the `tb-…` handles of the tool hunts in
the run (`app/utils/muted_handles.py`), so muted work stays readable on
demand.  The Session
Context block carries a "Folded tool turns" paragraph telling the model
that its own hunts will be replayed folded, so anything a later step needs
from the middle of a search belongs in its final text or a store.
When the provider still refuses a request as too large, the spans a turn
left unfolded are folded in the live message list and the request is sent
again within the same turn (`app/utils/overflow_resend.py`,
`design/context-overflow-recovery.md`). A turn a person sent that still
does not fit is held for the recovery card (`app/utils/overflow_hold.py`);
a server-started turn applies the planner's plan itself
(`app/utils/overflow_unattended.py`): added files to handles, muting,
shedding, the user's files, then a handoff with a trimmed file set, then
a report to its parent.
Measurement and rationale: `design/tributary-fold.md`.

Documents attached to a message follow the same principle on the human side.
When the message is sent the attachment is given a path
(`POST /api/attachments`, `app/utils/attachment_store.py`): a file with the
same name and bytes already in the project is referenced in place, and
anything else is copied to `.ziya/attachments/<conversation>/`.  An
attachment over `contextManagement.auto_add_token_limit` is never sent
inline; the model receives one line with the path and size and reads the
file with its tools.  A smaller one is sent in full on its own turn and the
next three, and as that line once four human turns follow it
(`ATTACHMENT_GRACE_TURNS`, `frontend/src/utils/messageBody.ts`).  The grace
is fixed, not pressure-gated.  Rationale and open items:
`design/attachment-handles.md`.

On the detection side, a model-written fence in the tool-display format
whose body has the shape of a tool *result* (the Layer C dict signature:
`success`/`message`/`path`/`bytes_written`…) is treated as a fabricated
outcome and aborts the iteration for retry, rather than being passed
through as a plain code block where it would read as a legitimate sample.
A fake fence with a prose or code body still passes through, so the
format can be quoted when discussing it.

### In-app links (`ziya://`)

`app/utils/ziya_links.py` and its mirror `frontend/src/utils/ziyaLinks.ts`
define the one address format the model can write for something inside
this install: `ziya://project/<projectId>`, `ziya://chat/<conversationId>`,
`ziya://chat/<conversationId>/<messageIndex>` (0-based, the index
`chat_search` reports). The chat-history tools attach a `link` to every
result and carry the format hint in their descriptions, so the model learns
it where it receives the ids. On the browser side `ZiyaLinkNavigator`
(mounted in `AppProviders` under `ChatProvider`) owns one capture-phase
document click listener: any `<a href="ziya://…">`, however it was rendered,
is swallowed before the browser sees an unknown scheme, the owning project
is taken from `conversations` state or `GET /api/v1/chats/{id}/locate`
(cross-project chat index), `switchProject` runs if it differs, and the
conversation is opened with `loadConversationAndScrollToMessage`. Chat links
carry no project id on purpose: a conversation can be moved between
projects and the id alone still resolves.

---

## File Tree & Context

The browser requests the project file tree from `GET /api/folders`, which triggers a background scan with gitignore-aware filtering. Token counts per file are estimated during the scan.

Files selected by the user are sent in the chat payload as relative paths. The server reads their content and injects it into the system prompt as annotated file blocks with line numbers.

External paths (outside the project root) can be added via `POST /api/add-explicit-paths`. These are tracked in `_explicit_external_paths` (in server memory, one set per project root; `app/utils/external_paths.py`) and in the folder cache under a `[external]` key. A folder added to one project is not readable from, or an Apply target in, another project open on the same server. The security check in `apply_changes` uses `is_path_explicitly_allowed()` to permit writes only to the project root or explicitly added external paths.

The `[external]` data is stored in the same `_folder_cache` entry that `/api/folders` reads from. The cache key is resolved via `get_project_root()` (request-scoped ContextVar → `ZIYA_USER_CODEBASE_DIR` → cwd), so `POST /api/add-explicit-paths` requests must include the `X-Project-Root` header to ensure the write targets the correct cache entry. On the frontend, WebSocket `file_added` events for `[external]` paths trigger a full `fetchFolders` refetch rather than incremental tree insertion, because the flat broadcast path format doesn't match the nested `{children}` structure the server builds for external directories.

External directories are listed on demand (`app/utils/external_tree.py`). A directory node whose listing is missing or incomplete carries `_lazy: true`; the frontend renders it as an expandable folder and fetches it with `GET /api/external-dir?path=…` (one level, or `recursive=true` for a bounded whole-folder walk when the user checks it). Startup restore (`restore_external_paths_for_project`) only re-registers saved paths as lazy nodes, and `/api/folders?refresh=true` calls `refresh_external_listings`, which re-lists only directories already listed. `/api/external-dir` serves only paths at or under an added external path and outside the project root.

---

## Diff Application Pipeline

Code changes suggested by the model are applied via `POST /api/apply-changes`. The pipeline (`app/utils/diff_utils/pipeline/pipeline_manager.py`) tries strategies in order:

1. **System patch** (`patch -p1`) — fast, handles most well-formed diffs
2. **Git apply** (`git apply`) — handles edge cases that `patch` misses
3. **Difflib** — Python-based fuzzy matching for diffs with wrong line numbers or whitespace issues
4. **LLM resolver** (future) — for structurally complex cases

Each hunk is tracked independently through the pipeline. The result reports per-hunk status (succeeded, failed, already-applied) so the UI can show partial success accurately. Failed hunks include the pipeline stage where they failed and why.

The hunks one stage leaves over go to the next stage as a smaller diff, so a hunk has two numbers: its id in the pipeline (its position in the diff as submitted) and its number in the diff a stage is reading. Statuses are kept by pipeline id. A list handed to an applier, such as the difflib stage's skip list, holds the applier's numbers; `hunk_id_mapping` in `run_difflib_stage` converts between the two. Two further rules protect lines no hunk mentions: `patch`'s per-file summary line (`1 out of 5 hunks failed`) and the rejected hunk bodies printed after it are not hunk statuses, and the difflib stage's structure rebuild (`_apply_changes_by_structure`) drops a file line only when the hunk removes it or adds it back, declining when it finds lines it cannot account for (`tests/test_diff_apply_context_loss.py`).

Two normalisations happen once, at pipeline entry, so every stage sees the same text: the `\`` transport escaping the model preserves from its context is undone (grounded in the target file, so a JS template literal's genuine `\`` is left alone), and hunk header counts are recomputed from the body. A count-less header (`@@ -63 +63 @@`, one line each side) is valid at every stage. The difflib stage preserves the file's own context lines by walking the hunk's raw ` `/`-`/`+` markers, never by content-matching old against new lines.

The recounted header is deliberately **not** what the git-apply and difflib stages receive on the fallthrough path (patch failed, then git apply failed): the recount pass carries system-patch-specific heuristics that regress `git apply`, so those stages get the original text and the parser's own body-vs-header reconciliation. That reconciliation only raises counts that are 2+ lines under on both sides; a one-line undercount, or an undercount paired with an overcount, keeps the model's number. Every consumer of `old_count` in the difflib stage must therefore treat it as a lower bound and size by the body where it matters — the overlapping-hunk merge now does (`max(old_count, len(old_block))` per hunk). `ZIYA_FORCE_DIFFLIB=1` runs difflib on the *recounted* text, so a test under that flag does not exercise this route; drive `run_difflib_stage` with the raw diff to test it.

The streaming **diff verifier** (`app/utils/diff_validation_hook.py`) runs this same pipeline on a temporary copy of the *current* file when a fence closes. It runs once, after the whole stream. In the web chat the stream stays open across applies (the diff-apply hold), so the verifier first asks the apply ledger (`apply_ledger.settled_parts`) and does not dry-run a fence that already has an apply result, or an earlier fence for a file once a later fence for that file has been applied: the Apply click is the authoritative outcome and the model is told of it by the hold. For a fence with no apply result, "already applied" is still the expected verdict if the file was changed another way, and a "both old and new content exist" verdict means the file is in a mixed state and is worth believing.

### Language Validation

After applying a diff, the pipeline runs a **language-specific validator** (`app/utils/diff_utils/language_handlers/`) to catch syntax errors before writing to disk. Handlers exist for Python, TypeScript, JavaScript, Java, C++, and Rust.

The TypeScript handler uses `tsc` when available (preferring a project-local `node_modules/.bin/tsc`). Because tsc cannot validate isolated files (missing imports, tsconfig context), the handler passes `--isolatedModules --noResolve` and only treats **syntax errors** (TS1xxx) as hard failures. Import/type resolution errors (TS2xxx+) fall back to basic bracket-matching validation. For `.tsx` files, the handler uses the correct file extension and `--jsx react-jsx` so JSX syntax is parsed correctly.

When tsc reports only non-syntax diagnostics (TS2xxx+), the handler trusts tsc's syntax analysis and returns valid — it does not fall back to heuristic validation.  When tsc is completely unavailable, the fallback path uses bracket-matching as the structural gate; additional heuristic checks (semicolon usage, angle bracket balance, `any` type usage) are logged as debug warnings but do not block diff application, since they produce too many false positives on real-world TSX/JSX files.

The Rust handler follows the same shape with `rustc`. The file it checks is one module of a crate with the rest of the crate absent, so `rustc --crate-type lib --emit=metadata --cap-lints allow` (edition from the nearest `Cargo.toml`, default 2021) will always report unresolved `use crate::…` paths, missing `mod` files and unknown derive macros. Those are resolution errors and are ignored. Only **parse-class** diagnostics (no error code, or one of the lexer/parser codes such as E0765 unterminated string) count, and only when the pre-patch file did not already have the same one — so an unclosed brace the patch introduced is refused and named by line, while a module that merely cannot see its crate is not. Style is never judged: elided lifetimes, re-exports and uncommented `unsafe` are all valid Rust. Without `rustc` the check is delimiter balance with comments, strings and char literals skipped.

---

## Frontend React Context Architecture

The frontend uses a **slice context** pattern to prevent cascade re-renders. State is owned by a single `ChatProvider` but exposed through focused contexts so consumers only subscribe to the state they need.

```
ChatProvider  (state owner — frontend/src/context/ChatContext.tsx)
    │
    ├── ScrollContext         scroll position, auto-scroll, direction
    ├── ConversationListContext  conversations[], folders[], CRUD operations
    ├── ActiveChatContext     current messages, streaming maps, editing state
    └── StreamingContext      read-only streaming flags (isStreaming, etc.)
```

**Why slices?** A monolithic context with ~55 dependency items causes every state change to re-render all 25+ consumers. During streaming (60Hz updates to `streamedContentMap`), this forced `FolderTree`, `ProjectManagerModal`, and other unrelated components to re-render. The slice pattern keeps the state management code centralized in `ChatProvider` while delivering narrow subscriptions.

**Important:** `ChatProvider` must **not** subscribe to `FolderContext` (e.g. via `useFolderContext()`). Because `ChatProvider` is the root of the entire conversation tree, subscribing to folder state would cause a full re-render every time the user checks or unchecks a file. File selections are managed entirely within `FolderContext` and persisted via `sessionStorage`.

| Context | Key consumers | Changes when |
|---|---|---|
| `ScrollContext` | App, Conversation | User scrolls or auto-scroll fires |
| `ConversationListContext` | FolderTree, FolderButton, Debug, DelegateLaunchButton | Conversation/folder CRUD |
| `ActiveChatContext` | Conversation, SendChat, StreamedContent, EditSection | Message streaming, editing |
| `StreamingContext` | MarkdownRenderer sub-components | Streaming starts/stops |

**Migration path**: Components that previously called `useChatContext()` are incrementally migrated to the appropriate slice hook (`useScrollContext()`, `useConversationList()`, `useActiveChat()`, `useStreamingContext()`). The monolithic `useChatContext()` remains available for complex consumers that span multiple slices.

**Value object hygiene:** The `useMemo` value object in `ChatProvider` must contain only flat keys that match the `ChatContext` interface — no grouped sub-objects (they compute values that no consumer reads) and no state counters that are never incremented (they waste dependency-array slots without triggering updates). Tests in `ChatContextValueHygiene.test.ts` enforce this.

### Conversation Shell Loading & Data Integrity

On startup, `ChatProvider` loads **conversation shells** (`db.getConversationShells()`) — lightweight objects with only the first and last messages — so the sidebar renders immediately. Full message data for the active conversation is lazy-loaded afterward.

A defense-in-depth guard prevents shell data from being written back to persistence stores, which would destroy middle messages:

| Layer | Location | Mechanism |
|---|---|---|
| Shell markers | `db.getConversationShells()` | Each shell carries `_isShell: true` and `_fullMessageCount: N` |
| Save blocker | `queueSave()` in ChatProvider | Blocks wholesale saves when React state contains shells |
| Fast-path disable | `queueSave()` cache logic | Disables the `otherProjectConvsCache` optimization when shells are present, forcing a full IndexedDB read |
| Write guard | `db._saveConversationsWithLock()` | Rejects any conversation where `_isShell && messages.length < _fullMessageCount` |
| Flag clearing | Lazy-load and server sync | `_isShell` is cleared when full messages are loaded |
| Save debounce | `queueSave()` debounce block | When `changedIds` is provided, coalesces saves within a 300ms window to prevent rapid-fire IDB writes during streaming |

The markers are transient (never persisted to IndexedDB or the server). They exist only in React state during the window between shell load and full data load.

### Message Count Regression Guards

Beyond shell detection, a separate defense layer prevents *any* merge or sync operation from reducing the number of messages in a conversation. This addresses a class of bugs where partial data (from stale server copies, interrupted syncs, or cache inconsistencies) could silently overwrite complete conversation histories.

| Layer | Location | Mechanism |
|---|---|---|
| Server bulk-sync | `app/api/chats.py`, `app/utils/chat_message_ops.py` | Merges messages **by id**: can add messages and update client-owned metadata (mute, feedback flags) but never removes a message or changes its content (`id`, `role`, `content`, `images`, `timestamp`). See "Message-level operations" below |
| SERVER_SYNC merge | `utils/syncMerge.ts` mergeServerChat | Works from the chat-list summary only: it overlays server metadata and never replaces local messages. Bodies arrive through bulk hydration, which adopts the server copy; that is safe because the server record can only shrink through the explicit delete/rewind endpoints (see "Message-level operations"). A server-only chat titled "New Conversation" counts as an empty shell (skipped, and GC-deleted on the server once stale) only when the summary reports `messageCount === 0` |
| In-memory preservation | `ChatContext.tsx` setConversations updater | Compares merged conversation message count against React state; keeps whichever has more |
| Lazy-load guard | `ChatContext.tsx` loadConversation | IDB and server lazy-load only accepted when loaded message count ≥ current count |
| Delegate fetch guard | `ChatContext.tsx` loadConversation | Background delegate fetches won't overwrite local messages if server has fewer |
| Shell append guard | `ChatContext.tsx` addMessageToConversation | Detects when a message is being appended to a shell conversation and triggers async recovery from IDB before appending |
| IDB dedup guard | `db.ts` _saveConversationsWithLock | Shell entries never overwrite non-shell entries in the same save batch |
| Cross-tab merge guard | `ChatContext.tsx` mergeConversations | Cross-tab BroadcastChannel merge rejects remote versions with fewer messages even if `_version` is newer, unless every missing message is listed in the remote record's `_deletedMessages` (an explicit delete or rewind in the other tab; `utils/syncMerge.ts` `shrinkExplainedByTombstones`) |
| IDB read-before-write guard | `db.ts` _saveConversationsWithLock | Before every IDB write, reads existing record and preserves messages for any conversation where the write would reduce count |
| Retention timestamp | `retentionPurge.ts` | Retention decisions use `lastAccessedAt` (most recent activity), not `createdAt` — an old conversation still in active use is never purged |

### Message-level operations

Because bulk-sync can no longer shrink or edit messages, every user action that does has its own endpoint, and the frontend calls it directly:

| User action | Frontend site | Endpoint |
|---|---|---|
| Resubmit an earlier question | `Conversation.handleResubmit` | `POST /chats/{id}/rewind` |
| Edit a question and resubmit | `EditSection.handleSubmit` | `POST /chats/{id}/rewind` with `text`/`images` |
| Edit a message in place | `EditSection.handleSave` | `PATCH /chats/{id}/messages/{mid}` |
| Delete a muted message / discard an unanswered question | `Conversation.handleDiscard` | `DELETE /chats/{id}/messages/{mid}` |

- **Rewind before the new turn.** The frontend awaits `rewind` before starting the resubmitted turn. bulk-sync only adds messages, so a rewind that landed after the new answer had synced would remove that answer too.
- **Tombstones.** Removed messages are recorded on the chat record in the server-owned `_deletedMessages` field (ids, plus content fingerprints for legacy messages), so an older copy pushed by another tab cannot bring them back. bulk-sync always keeps the on-disk value.
- **Legacy messages without a stable id.** `conversationToServerChat` mints a new `msg-…` id on every push for a local message that has none. The merge matches those by role and content against server messages not yet matched, and adopts the server id. The merged list then differs from what the client sent, so the record's `_version` moves past the client's, and the next pull hands the client the server ids. Endpoints accept a locator (`index`, `role`, `contentHead`, `contentLength`, counted in code points) for a message whose server id the client doesn't know, and refuse with 409 when it is ambiguous.
- **Locking.** Every read-modify-write (bulk-sync per chat, and each endpoint) holds `chats/.messages.lock` (flock), because two servers can share `~/.ziya`. Taking the lock again on a thread that already holds it raises `RuntimeError`; it would otherwise wait on itself.
- **Locked edits.** A writer that changes part of a record calls `edit_record` (`app/utils/chat_message_ops.py`): the record is read, changed and written while the lock is held, and `_version` moves forward. The context tools, the record of files a conversation wrote, the reference list, `ChatStorage.touch`, `update` and `add_message`, the global flag and the handoff draft endpoints use it. Still writing a copy read earlier: the delegate manager's status writes, the timestamp-repair endpoint and the duplicate-chat repair at startup.
- **Field-level writes.** A writer that edits a few fields of a record it read earlier (the turn-start context budget, exclusion reconcile and file selection) does not write its copy back. `save_changed_fields` (`app/utils/chat_message_ops.py`) takes the lock, re-reads the record and writes only the fields that writer changed, so a message appended meanwhile is kept and `_version` never goes backwards. A record deleted meanwhile is not recreated.

This is step 1 of "Turn authorship" in `design/conversation-single-writer.md`. The resubmit/edit rewind becomes the first step of the server turn endpoint in step 3.

### Read-Purity of Chat Endpoints

The `GET /chats/{chat_id}` endpoint is a pure read — it does **not** update
`lastActiveAt` or any other timestamp.  `lastActiveAt` is only bumped by
actual mutations: `add_message`, `update`, and `bulk-sync`.

This is a deliberate design choice.  The periodic SERVER_SYNC loop full-fetches
conversations via this endpoint when it detects version mismatches.  If the GET
had a side effect of touching `lastActiveAt`, every synced conversation would
appear "just used", corrupting the sort order in the sidebar.  The same
`lastActiveAt` field drives data-retention expiry, so a touch-on-read would also
prevent old unused conversations from being cleaned up by the retention policy.

#### Known Limitation: Direct IDB Writers

Several UI paths (`ChatHistory.tsx` rename/delete, `MUIChatHistory.tsx` rename/delete/fork) call `db.saveConversations()` directly, bypassing `queueSave`. These write the entire conversations array as a single IDB record. If `queueSave` is also running (e.g., from streaming), the two writes are serialized by `navigator.locks` but read stale data — a TOCTOU (Time-of-Check-to-Time-of-Use) race. The IDB read-before-write guard mitigates the most dangerous outcome (message loss) by preserving higher message counts from the existing IDB record. Metadata changes (title, folder) from the losing writer may still be lost and require a retry. A future refactor should route all conversation mutations through `queueSave`.

### Folding Child Conversations

Conversations nest under the conversation they came from (`branchedFrom`):
spawned children, forks, branches and handoff continuations. The user can
fold a parent's children from the count button on its row or the row's ⋮
menu. `utils/chatTreeChildren.ts` holds the rules and is pure; it runs in
`flattenVisibleNodes`, on the output of the tree memo, so the cached tree
and its hashes are untouched. Every parent starts folded; the user's
choices are held for the page session and not stored. While a sidebar
filter is on (time window, pinned, colour or label) a parent starts open
instead, since the filter has already removed the children that do not
match, and the folds set in that view are kept apart and dropped when the
last filter is cleared. A folded
parent gets a synthetic row counting its hidden children by state; the
child holding the open conversation, and any task-plan folder, is never
hidden. The row ends with the newest activity among the hidden children at
any depth ("↳ 4m"). Activity also rolls up through conversation children
for sorting (`utils/chatTreeActivity.ts`): a conversation sorts by the
newest time under it and rises to the active group while anything under
it runs, and the folders above it do the same.

### Null-Safety in Sidebar Tree Rendering

While a parent awaits child reports, a small spinner below its message box
shows “Waiting for N children · You can keep chatting.” It counts outstanding
reports, not running turns: children that already reported or were given up
on no longer count. Sending messages remains available. The indicator polls
the read-only `/api/v1/chats/{id}/supervisor/wait` endpoint while the tab is
visible, and clears when no reports remain and nothing under the parent is
still working. The line also says when anything under the parent last did
something, and "Show tree" lists every conversation under it with its
state, last activity, what its turn is held on, and recent supervisor
actions (`app/utils/spawn_digest.py`). The tree is never written to the
transcript. Reduced-motion settings stop the animation.

The chat sidebar (`MUIChatHistory`) computes a tree from conversations and folders inside a `useMemo`. A lightweight FNV-1a hash detects whether inputs have changed. Because `useMemo` runs during rendering, any unhandled exception here crashes the entire page — React error boundaries don't catch errors thrown during the render phase of hooks.

**Key defensive measures:**

| Layer | Location | Mechanism |
|---|---|---|
| FNV hash null guard | `MUIChatHistory.tsx` treeDataRaw | All `fnv()` inputs use `\|\| ''` fallbacks so null/undefined fields produce empty-string hashes instead of TypeErrors |
| Tree node name guard | `MUIChatHistory.tsx` treeDataRaw | `name: conv.title \|\| 'Untitled'` prevents null names from reaching the row renderer |
| Shell normalization | `db.ts` getConversationShells | Filters out entries with no `id` and normalizes `title` to `'Untitled'` before returning |
| Merge normalization | `ChatContext.tsx` mergeConversations | Normalizes `title` and `messages` on every merged conversation before setting state |
| Error boundary | `MUIChatHistory.tsx` (export wrapper) | A `ChatHistoryErrorBoundary` wraps the sidebar so rendering crashes show a retry button instead of a white screen |

**Root cause:** `setConversations` is a raw `useState` setter called from 40+ locations. Many of these paths — server sync, cross-tab BroadcastChannel, delegate polling, lazy loading — can introduce conversations with null or undefined `title` fields. The validation in `queueSave` only runs on the persistence path, not on all state-setting paths. The defensive measures above ensure the rendering layer is resilient regardless of what data enters state.

### Tree Rebuild Caching (FNV Hash Fast Paths)

The `treeDataRaw` useMemo in `MUIChatHistory` uses two FNV-1a hashes to skip expensive work:

| Hash | Inputs | Purpose |
|---|---|---|
| Structural hash | folder IDs, names, parentIds, conversation IDs, titles, folderIds, delegate status | If unchanged → return cached tree (zero work) |
| Sort hash | conversation lastAccessedAt, pinned folder set, pinned conversation set | If only this changed → sort-only fast path (shallow-copy + re-sort, skip full rebuild) |

Both hashes MUST be stored in refs (`lastTreeDataInputsRef`, `lastSortHashRef`) at the end of every code path (full rebuild AND sort-only). If either ref is not updated, subsequent renders see a hash mismatch and fall through to a full O(N×M) rebuild — which with hundreds of conversations causes main-thread stalls and crashes during streaming.

The sort-only fast path creates **shallow copies** of all tree nodes (via `cloneNode`) before mutating. This is essential because `treeData` React state may still hold references to the previous tree — mutating in place violates React's immutability contract and causes inconsistent renders during concurrent updates (e.g. streaming + SERVER_SYNC poll in the same frame).

### Circular Folder Reference Protection

The sidebar tree is built from folders with `parentId` references. If a folder's `parentId` equals its own `id` (self-reference) or two folders reference each other (mutual cycle), the tree-building code creates a circular data structure. Six recursive functions then hit infinite recursion → stack overflow → page crash. This is the most common cause of "entire page crashes" because the crash occurs inside `useMemo` during render, bypassing all error boundaries.

**How circular references enter the system:** Server sync (`listServerFolders`) passes `parentId` from the server with no validation. Corrupted server data from race conditions in drag-drop folder moves can produce `parentId === id`.

**Defenses:**

| Layer | Location | Mechanism |
|---|---|---|
| Self-ref guard | `MUIChatHistory.tsx` tree building | `folder.parentId !== folder.id` check before adding a folder as child of its parent |
| Depth limits | `flattenVisibleNodes`, `rollUpConversationCount`, `sortRecursive`, `removeNodeFromTree`, `anchorFolder`, `reanchor` | All recursive functions cap at depth 20 |
| Visited-set | `flattenVisibleNodes` | Tracks seen node IDs to break cycles even within the depth limit |
| Error boundary | `MUIChatHistory.tsx` export wrapper | `ChatHistoryErrorBoundary` catches any residual crashes and shows a retry button |

---

### Server Memory Management

Several server-side data structures track per-conversation state across requests. Without bounds, these grow unboundedly over long server sessions and can reach multiple GB.

**Bounded structures:**

| Structure | Location | Eviction Strategy |
|---|---|---|
| `FileStateManager.conversation_states` | `app/utils/file_state_manager.py` | LRU cap (20 conversations) + TTL (1 hour). Eviction runs on every `initialize_conversation()` and `_save_state()` call. Each conversation stores 4 copies of every selected file's content for change tracking. |
| `ExtendedContextManager._conversation_states` | `app/utils/extended_context_manager.py` | LRU cap (50 entries) + TTL (2 hours). Eviction runs on `activate_extended_context()`. |
| `GlobalUsageTracker.conversation_usages` | `app/streaming_tool_executor.py` | 100-conversation cap (evicts oldest on overflow). Per-conversation list capped at 500 `IterationUsage` entries. |
| `stream_metrics['chunk_sizes']` | `app/streaming_tool_executor.py` | Rolling window of last 100 entries per stream. |
| `PromptCache._cache` | `app/utils/prompt_cache.py` | TTL (1 hour) + LRU cap (200 entries). Lazy eviction on read; forced cleanup every 30 min by `_periodic_memory_cleanup`. |
| `_prompt_cache` (prompts_manager) | `app/agents/prompts_manager.py` | LRU cap (50 entries). Evicted on overflow; cleared on model switch. |
| `DelegateManager` plan state | `app/agents/delegate_manager.py` | Terminal plans evicted after 2 hours of inactivity by `_periodic_memory_cleanup`. Running plans are never evicted. |
| `ThreadStateManager.thread_states` | `app/utils/file_cache.py` | Cap (100 threads). Dead threads pruned lazily when cap is exceeded. |

**Per-request structures** (garbage collected when the request ends):

| Structure | Scope | Notes |
|---|---|---|
| `conversation` list in `stream_with_tools()` | Single request | Grows over tool iterations (up to 200). Includes full assistant text + tool results per iteration. |
| `StreamingToolExecutor` instance | Single request | Created per-request, not cached. All instance state (`_tool_param_sets`, `_content_optimizer`, etc.) dies with the request. |

**Tuning:** The constants `_MAX_CONVERSATIONS` (default 20) and `_CONVERSATION_TTL_SECONDS` (default 3600) in `file_state_manager.py` control the primary memory bound. Increase `_MAX_CONVERSATIONS` to support more concurrent active conversations at the cost of higher baseline memory.

---

## Structured Memory System

Ziya maintains a persistent knowledge store across sessions so the model
behaves like a colleague who was in every previous meeting.  The system is
local-first (all data in `~/.ziya/memory/`), human-owned (approve/edit/delete),
and invisible when working correctly.

> **Opt-in (experimental):** Memory is disabled by default. Enable with
> `--memory` on the command line or `ZIYA_ENABLE_MEMORY=true` in the
> environment.  When disabled, no memory tools appear, no background
> extraction runs, and no memory prompt sections are injected.

### Phase 0 — Flat Store

All memories live in a single JSON file (`memories.json`).  Each entry has:
- **content**: A distilled principle or fact (not raw transcript)
- **layer**: `domain_context`, `architecture`, `lexicon`, `decision`,
  `active_thread`, `process`, `preference`, `negative_constraint`
- **tags**: Free-form keywords for search
- **status**: `active`, `pending`, `deprecated`, `archived`
- **scope**: Optional project-path weighting

### Extraction Pipeline

New memories are produced automatically by a post-conversation pass
(`app/memory/extractor.py:run_post_conversation_extraction`) and by explicit
`/remember`. Work never auto-flows into durable memory — extraction produces
*proposals*, and the user approves. The pass is a funnel tuned for the
right amount of knowledge at the right granularity:

1. **Model-based admission triage.** Conversations too short
   (`MIN_HUMAN_TURNS`) are skipped, then a lightweight model **triage** call
   (`app/memory/extractor.py`) decides whether the conversation carries
   durable knowledge worth extracting. This replaces the former user-turn-only
   regex salience gate, which skipped ~1 in 5 conversations outright (a fact
   taught only in an assistant turn produced zero memories). The surviving
   conversations are sliced into topic-coherent windows for extraction. Set
   `ZIYA_MEMORY_TRIAGE_DISABLED=1` to fall back to the legacy regex gate.
2. **Extraction with an atomicity contract.** The extraction prompt asks for
   **one self-contained fact / decision / principle per memory, 1–3
   sentences** — distinct durable facts are split, not fused into a
   multi-fact blob, and only genuine paraphrases are collapsed. This is the
   lever that keeps memories atomic and findable rather than "too specific
   details in very few memories."
3. **Structural quality gate** (`quality_gate`) drops candidates that are
   transient/session-specific by structure (CSS/layout tweaks, bare code
   identifiers, file-line references, refactoring chatter) or violate the
   length bounds (`MIN_CONTENT_CHARS`..`MAX_CONTENT_CHARS`), so debug-session
   trivia does not reach the store.
4. **Dedup / corroboration** against existing knowledge (embedding-based when
   available; keyword fallback otherwise) merges near-duplicates and bumps
   corroboration counts instead of minting paraphrases.
5. **Graded two-track probationary lifecycle** (`app/memory/lifecycle.py`).
   Survivors enter a probationary queue keyed to an **activity counter**
   (activity-based TTL, not wall-clock, so a vacation never silently archives
   entries). Each proposal is graded at proposal time for **quality**
   (durability 0.40 · atomicity 0.35 · self-containment 0.25, clamped by
   structural checks). Promotion then follows two tracks: proposals in the
   fast-track layers (`architecture`, `decision`, `negative_constraint`)
   promote on **graded quality alone** — no corroboration — once past a short
   minimum age, because a durable fact taught once never corroborates and used
   to decay unread (~88% of proposals). All other layers keep the existing
   corroboration-or-use bar; corroboration is a confidence bonus everywhere.
   Decay still archives low-grade, contradicted, or non-fast-track proposals
   after `ARCHIVAL_AGE_THRESHOLD` activity ticks.
   Ticks are counted **per domain** (`app/utils/memory_clock.py`,
   `~/.ziya/memory/domain_clocks.json`): each project has its own clock,
   which advances at most once per conversation per day, and each proposal
   is stamped with every clock when it is made.  Its age is the sessions
   since then across the projects in its provenance collection, so a
   proposal learned in one domain does not age while you work in another,
   and parallel jobs in one domain each count once.  Proposals with no
   project use the global session count.  A proposal whose domain has had
   no session for 90 days is archived as `dormant`.  Unstamped (legacy)
   proposals keep the old global counter.  The Proposals API reports the
   same per-domain age and `would_promote` that the next sweep will use. The fast-track layer set,
   quality threshold, and minimum age are overridable via
   `ZIYA_MEMORY_FAST_TRACK_LAYERS`, `ZIYA_MEMORY_FAST_TRACK_THRESHOLD`, and
   `ZIYA_MEMORY_FAST_TRACK_MIN_AGE`.

Retrieval is by keyword/tag/layer search (`MemoryStorage.search`), which
sub-tokenises compound identifiers (e.g. `run_post_conversation_extraction`
→ `run`/`post`/`conversation`/`extraction`) so a natural-language query
matches the memory that names the entity, plus an optional mind-map walk.

Quality is measured against a golden set with a 5-dimension rubric
(coverage, precision, granularity, self-containment, retrievability) by
`scripts/memory_quality_score.py`.

### Tools

The model interacts with memory through six builtin MCP tools:

| Tool | Purpose |
|---|---|
| `memory_search` | Keyword/tag/layer search across the flat store |
| `memory_save` | Direct save (user-initiated via `/remember`) |
| `memory_propose` | Agent proposes a memory for later user approval |
| `memory_retract_proposal` | Agent withdraws a proposal **it created this session** (own-session only; never approves — approval stays the user's gate) |
| `memory_delete` | Agent deletes a durable memory by id. One it saved with `memory_save` in **this** conversation goes without a prompt; any other (promoted from proposals, extracted, or from another conversation) opens the consent panel showing the memory's text. Same deletion path as the UI (`DELETE /api/v1/memory/{id}`), so mind-map refs and the embedding go too |
| `memory_context` | Browse mind-map handles — omit node_id for root overview |
| `memory_expand` | Load all memories under a node and its descendants |

### API Endpoints

| Endpoint | Method | Description |
|---|---|---|
| `/api/v1/memory` | GET | Status overview (counts, pending proposals) |
| `/api/v1/memory/search` | GET | Search memories by keyword/tag/layer |
| `/api/v1/memory/all` | GET | List all active memories |
| `/api/v1/memory` | POST | Save a new memory |
| `/api/v1/memory/{id}` | PUT | Edit a memory |
| `/api/v1/memory/{id}` | DELETE | Delete a memory |
| `/api/v1/memory/proposals` | GET | List pending proposals |
| `/api/v1/memory/proposals/{id}/approve` | POST | Approve a proposal |
| `/api/v1/memory/proposals/approve-all` | POST | Approve all proposals |
| `/api/v1/memory/proposals/{id}` | DELETE | Dismiss a proposal |
| `/api/v1/memory/mindmap` | GET | Full mind-map tree |
| `/api/v1/memory/mindmap/{node_id}` | GET | Node with children context |
| `/api/v1/memory/mindmap` | POST | Create/update a mind-map node |
| `/api/v1/memory/mindmap/{node_id}` | DELETE | Delete node (children reparented) |
| `/api/v1/memory/mindmap/{node_id}/expand` | POST | All memories under node tree |
| `/api/v1/memory/organize` | POST | LLM-powered clustering, relation extraction, and mind-map bootstrap |

See `design/structured-memory-system.md` for the full design rationale,
research foundation, and roadmap for Phases 1–3.

### Memory Browser UI

The frontend includes an interactive **Memory Browser** (`frontend/src/components/MemoryBrowser.tsx`) accessible via the 🧠 button in the header bar or the keyboard shortcut `Ctrl+Shift+M`.  It exposes the full memory architecture through five tabs:

| Tab | Purpose |
|---|---|
| 📊 Dashboard | Stat cards (total, proposals, domains, cross-links, review items), layer distribution ring chart, top-5 most important memories |
| 🌐 Knowledge Graph | Force-directed SVG visualization of mind-map nodes (large circles) and individual memories (colored dots).  Nodes are draggable; links show parent-child, cross-links, and memory refs.  Importance maps to node size/glow, layer maps to color. Click a memory node to jump to it in the Explorer tab. |
| 📚 Explorer | Searchable, filterable list of all memories with inline edit, delete, and real-time search.  Memories show layer badge, importance stars, freshness label, and tags. |
| 💡 Proposals | Review queue for pending memory proposals.  Each card shows content, layer, tags, and age.  Approve individually or in batch. |
| 🩺 Health | Stale memories (90+ days unaccessed), oversized mind-map nodes (12+ memories that should split), orphan memories (not linked to any node).  A status line shows when organize last ran and the current orphan count vs the auto-trigger threshold; organize also runs on the `memory_organize` system job (checked every 6 hours, fires when orphans are pending or the last run is over 24 hours old — see "Periodic System Jobs").  While memory is paused after an infrastructure outage, the tab label shows ⏸ and a warning banner names the failure kind, the passes that hit it and how long ago, with a **Resume memory** button (`POST /api/v1/memory/resume`; `GET /api/v1/memory/pause` supplies the record).  The review lists are read from `GET /api/v1/memory/review` through `normalizeReview` (the endpoint's `stale_memories` / `orphan_memories` / `large_nodes` keys onto the tab's `stale` / `orphans` / `oversized_nodes`) and hydrated from the already-loaded full records, since the endpoint returns slices without `layer`, `importance` or `last_accessed`.  "Organize Knowledge" triggers LLM-powered clustering and relation extraction; "Run Maintenance" runs mind-map repair (dangling refs, duplicate roots, stray placement, the provenance rebalance and collection split — its `repaired` result reports each count) and then cell division and cross-link discovery (no LLM, non-destructive).  Organize's corpus-cleanup step reviews each memory **once**: a memory the judge keeps is stamped `cleanup_reviewed_at` and is never sent to it again, because organize runs about every 6 hours and re-judging the whole corpus on every run compounded a small false-positive rate into large losses.  Limits are enforced in code, not only in the prompt: `decision` and `negative_constraint` memories are never removed as junk and are absorbed only into a memory of the same layer, only ids in the batch can be acted on, and at most 25% of a batch (rounded up) is removed per call.  It also never hard-deletes: memories it flags as junk or absorbs in a merge are set to `status: archived` with `archive_reason` (`cleanup: <reason>` or `cleanup_merged_into:<id>`), which removes them from the prompt, search and mind-map but keeps them recoverable.  A cleanup merge is applied only when it is a dedup: the merged text is at most 500 chars and no more than the longer input plus 20% or 40 characters, whichever is larger (so a short memory can still gain a clause of detail), and the tag union is capped at 6 (unbounded merges once fused ~15 facts into one 2,777-char memory).  `scripts/split_fused_memories.py` splits memories that already grew and archives the original with `split_into:<ids>`.  Both buttons show a spinner while running.  An embedding-coverage line (`Embeddings: N/M memories (P%)`) warns when memories are missing vectors — since embedding-centroid cross-linking can only see embedded memories — and surfaces a **Backfill Embeddings** button when coverage is partial. |
### Knowledge Organization

The **memory organizer** (`app/memory/organizer.py`) uses LLM calls to build
mind-map structure from unorganized memories, followed by a deterministic
global consolidation pass that keeps the map from fragmenting:

1. **Clustering** — Groups memories into thematic domains (e.g. "Network Architecture", "AI Tooling") via a service model call.  Batched for large corpora, but each batch is now placed against a **live** root inventory refreshed between batches (with a target-count hint), so two batches no longer mint parallel roots for the same domain.
2. **Placement** — Creates mind-map nodes for each domain and assigns memories to them.  `_find_matching_node` merges with an existing domain on strong score OR sufficient handle/tag Jaccard overlap (plurals folded, generic words discounted), so near-duplicate domains fold together instead of spawning roots.
3. **Global consolidation** (`consolidate_mindmap`, no LLM, deterministic) — runs on every `reorganize` after bootstrap and enforces the structural invariants: repair dangling refs and prune empty leaves, merge similar roots, fold low-occupancy nodes (children into parents, tiny roots into a sibling or a `domain_general` bucket) so **every node holds ≥ `MIN_NODE_OCCUPANCY` (2)** memories, cap the root count at `MAX_ROOTS` (24), and enforce a single parent per node. On the real store this collapsed a bloated **97-root / 119-node** map to **8 roots / 12 nodes** with zero empty nodes and depth ≤ 2.
4. **Relation extraction** — Within each domain, identifies `supports`, `contradicts`, `elaborates`, and `depends_on` relationships between memories.
5. **Cross-link discovery** — Connects domains in different branches by two algorithmic signals (no LLM): ≥2 shared tags, and member-memory embedding-centroid cosine similarity (≥`ZIYA_NODE_CROSS_LINK_SIMILARITY`, default 0.62).  The embedding signal catches semantically-related domains that share no literal tags — the common case, since clustering assigns mostly-distinct tags per domain.
6. **Cell division** — Splits oversized nodes into focused children only when both halves would stay above `MIN_NODE_OCCUPANCY` and the node is a root (depth guard), so division never re-creates the fragmentation consolidation just removed.

Auto-triggers (`should_auto_organize`) when orphan memories exceed 15
(configurable via `AUTO_ORGANIZE_ORPHAN_THRESHOLD`), **or** when the map has
exploded into far more roots than the memory count warrants, **or** when a
large fraction of nodes are empty.

In addition to the orphan auto-trigger, organize runs **periodically** via the
internal system-job registry (see "Periodic System Jobs" below): the
`memory_organize` job is checked at most every 6 hours and fires only when
there are pending orphans OR the last organize is more than 24 hours stale, so
a stable corpus never burns LLM spend clustering nothing.

The API layer (`frontend/src/api/memoryApi.ts`) provides typed wrappers around all `/api/v1/memory` endpoints with shared constants for layer colors, labels, and icons.

### Periodic System Jobs

Internal maintenance that needs to run on a cadence (currently only
memory-organize) is handled by a small system-job registry
(`app/agents/system_jobs.py`) that rides the existing task-card scheduler
loop (`app/agents/task_scheduler.py`).  This reuses the scheduler's
single-writer guarantee — the `~/.ziya/scheduler.lock` heartbeat ensures
that across multiple Ziya servers sharing one `~/.ziya` home, exactly one
process fires these jobs.

A job is a `SystemJob(name, interval_s, gate, run)`:

- **interval_s** gates the *check* cadence, so the 15s scheduler tick does
  not run an O(N) store scan every tick.
- **gate** is a cheap synchronous predicate evaluated at most once per
  interval; it decides whether work actually happens *now*.
- **run** is the async work; exceptions are caught and logged per-job, so
  one job's failure never affects another job or the card-fire pass.

Per-job state (`last_check_ms`, `last_run_ms`, `runs_so_far`) persists to
`~/.ziya/system_jobs.json`.

This is the minimal first step toward a general user-task/workflow cron
kernel: the registry interface is a superset target, so a future
user-authored scheduled workflow becomes just another registered job
without changing the loop integration.

### Behavioral Activation

The memory system uses a two-zone prompting strategy to ensure the model
actively uses memory tools rather than ignoring them:

1. **Activation directive** (position 0 in system prompt) — a brief
   "IMPORTANT:" message priming the model to use memories silently and
   propose new ones.  Placed at the very start of the system message
   where attention weight is highest.
2. **Full behavioral guidance** (end of system prompt) — detailed rules
   for when to search, save, and propose.  Includes imperative triggers
   like "This is not optional" and "At the end of a substantive
   conversation, review what was discussed and propose any facts worth
   retaining."
3. **Per-turn core facts** (`<MemoryOverview>` block on the current user
   message, after the cache boundary) — the domain index plus up to
   ~2000 chars of stored facts **ranked by embedding similarity to the
   current question and the last few human turns** (one embedding call
   per turn; earlier turns are served from an in-process cache).  The
   `personal` layer is never injected.  Before 2026-11 the always-on tier
   was filled with priority layers in store order on the flat path (the
   same handful of negative constraints on every turn, measured at 1–2%
   downstream use) and injected nothing at all once a mind-map existed; a
   paired offline replay (`scripts/replay_core_policy.py`) put relevance
   ranking at 11–12% used@0.60.  `ZIYA_MEMORY_CORE_POLICY=store` restores
   the old selection.

### Search Ranking (ByteRover-informed)

Memory search uses a composite score combining three factors:

$$\text{score} = \text{keyword\_match} \times (0.5 + \text{importance}) \times (0.3 + 0.7 \times \text{recency})$$

- **keyword_match**: 3 for tag hit, 2 for content hit, 1 for layer hit
- **importance**: 0.0–1.0, starts at 0.5, bumps +0.05 on each retrieval (caps at 1.0)
- **recency**: exponential decay `exp(-0.01 × days_since_access)`, half-life ~70 days

Memories that are frequently retrieved naturally become "core" knowledge
(importance → 1.0), while stale memories decay in ranking without being deleted.

### Outage handling: pause with automatic retry

An infrastructure failure (expired credentials, network, throttling) is
never treated as a model answer.  `app/utils/infra_errors.py` is the one
classifier shared by the service-model resolver, the embedding provider,
the task system and the memory replay harness; `call_service_model` and
`embed_text` raise `ServiceInfraError` (a `BaseException`, so the memory
pipeline's fail-open `except Exception` handlers cannot turn it into
AGREES / ADD / "no embedding").  The memory entry points (extraction,
feedback, post-save maintenance, the lifecycle and organize jobs) abandon
the pass with nothing recorded, undo the domain-clock session tick, and
write `~/.ziya/memory/paused.json`.  The pause is a circuit breaker: while
it is open every entry point returns `skipped: memory_paused` without
calling anything and the system prompt says so, but after a probe wait
(`PROBE_BASE_S` = 5 min, doubling per consecutive failure up to 1 h) the
next entry point runs for real.  Success clears the pause automatically;
another outage re-arms it with the longer wait.  `POST /api/v1/memory/resume`
(the Health tab's **Resume memory**; `GET /api/v1/memory/pause` to inspect)
only skips the wait.  A network-shaped credential failure classifies as
`connection_error`, not `authentication_error` (`infra_errors.is_auth_failure`).

Because `ServiceInfraError` is a `BaseException`, `except Exception` never
catches it, and every path that can reach an embedding or service-model
call outside a memory pass needs a handler that names it.  Each call site
turns the outage into its own result, and each kind of entry point has a
backstop above the call sites:

| Path | On an outage |
|---|---|
| Prompt assembly (relevance ranking of memory facts) | Ranking is skipped for the turn, with a warning; the model call reports the outage |
| Chat stream | An error frame (`chat_turn_relay._pump`, `_keepalive_wrapper`, `stream_chunks`) |
| Intent and research-offer judges | "no": the turn ends normally |
| Builtin tool call | A tool error returned to the model |
| Until judge | The run is held and can be resumed |
| Improve judge, self-improve critic | Their failure verdicts; nothing is rewritten |
| Task run, task block | Held (`drive_run`, `execute_block`) |
| Delegate | Marked failed |
| HTTP route | 503 with `error_type` and `where` (`app/utils/infra_error_middleware.py`) |

In the browser, a chat response that closes without any data frame shows
an error pointing at credentials and the server log.

When adding a caller of `call_service_model` or an embedding function,
decide what the outage means there and catch `ServiceInfraError` by name.

### Auto-Maintenance (Phase 2)

Every `memory_save` call triggers automatic maintenance:

1. **Auto-placement** — the new memory is filed into the best-matching
   mind-map node.  Score is tag overlap **normalised by the node's tag-set
   size** (`overlap / sqrt(|node_tags|)`), so a node cannot win merely by
   having accumulated tags — raw overlap is monotone in node size and
   produced a "gravity well" root that held 145 of 252 memories with a
   509-tag tag set.  Placement also prefers nodes whose members share the
   memory's project (`scope.project_paths`): a node is *compatible* when
   the memory's project accounts for ≥20% of its members with known
   provenance (an empty node, or a memory without provenance, is
   compatible with everything); compatible nodes always outrank
   incompatible ones.  The gate is soft — with no compatible candidate the
   best topical node still wins, so the first memory of a new project is
   never left unplaced.  `repair_mindmap` (run before every placement and
   by the organizer) includes a **rebalance** pass that moves an
   already-placed memory when its node is provenance-incompatible, or when
   a compatible node out-scores it by ≥2× — near-ties are left alone so it
   does not fight organizer placement.  Moves are decided against one
   snapshot per run, so a large migration converges over successive repairs.

   Provenance is compared by **collection**, not raw project path
   (`app/utils/memory_collections.py`).  Projects join a collection when
   their memories sit together in small nodes (≤12 members, each project
   holding ≥25% of the node, summed `min(count)` ≥2), so one topic spread
   over several repositories is one collection, and a stray memory cannot
   fuse two unrelated projects.  Nothing but the mind-map is consulted.
   A node's **owner** collection is the plurality of its descendants'
   members (children were divided out of the node's own cluster), else of
   its own members.  Repair pass **2c** moves a group of ≥2 members whose
   collection is not the owner **only when it outnumbers the owner's own
   members on that node** (a flood) — to the best tag-matching node that
   collection owns, otherwise into a new root whose tags and handle come
   from the group's own tags.  This drains a well even when the foreign
   collection is the node's majority, which the ≥20% gate alone never does.
   A minority stays put: inference can miss a small repo of the same topic
   (one that never shares a small node with its siblings), and splitting
   it would strand topic knowledge.  The catch-all `domain_general` root
   is never a rebalance or split destination.
   A child node is scored only on tags its parent lacks: cell division
   copies parent tags onto the child, and scoring on those would pull
   generic parent-topic memories into an arbitrary child.  The organizer's
   `_find_matching_node` scales its tag-overlap term by
   `sqrt(|domain tags| / |node tags|)` for the same reason as placement.
   Part C, **member-derived node tags**, exists behind
   `MemoryStorage.NODE_TAGS_FROM_MEMBERS` (default off): repair pass 2d
   replaces a populated node's tags with the tags carried by ≥50% of its
   members (`member_node_tags`, capped at 12; `derive_tags` fallback when
   nothing is that widely shared), so tags stop accreting and cell division
   is no longer blocked by them.  The replay harness enables it as an
   ablation arm (`--overrides`) and sweeps `NODE_TAGS_MIN_SHARE`; it is
   turned on in production only once that measurement supports it.
2. **Cell division** — if the target node now exceeds 12 memories, the
   strongest tag cluster is split into a new child node.
3. **Cross-link discovery** — nodes in different branches sharing ≥2
   tags get bidirectional cross-links; an embedding-centroid pass
   additionally links nodes whose member memories are cosine-similar
   (≥`ZIYA_NODE_CROSS_LINK_SIMILARITY`, default 0.62) regardless of tag overlap.
4. **Auto-linking** — embedding cosine similarity against the full store
   finds the top-5 most similar memories.  Above 0.88 similarity,
   an `elaborates` relation is created; 0.75–0.88 creates a `supports`
   relation.  Links are bidirectional (new→existing and existing→new).
5. **Tag enrichment** — for memories with >0.80 cosine similarity, tags
   from the new memory propagate to the existing memory (up to 2 new
   tags, capped at 6 total).  This enables tag-based queries to find
   related content that was tagged differently across sessions.

Additional maintenance endpoints:

| Endpoint | Method | Description |
|---|---|---|
| `/api/v1/memory/review` | GET | Stale memories (>90 days), oversized nodes, orphans |
| `/api/v1/memory/maintenance` | POST | Full maintenance pass across all nodes |

### Performance

- **Read cache** — `MemoryStorage` caches the parsed memories list in
  memory, keyed by file mtime.  Subsequent searches within the same
  conversation skip disk I/O and ALE decryption.  Invalidated
  automatically on any write.
- **Retrieval escalation** — when keyword search returns empty and a
  mind-map exists, the out-of-domain response directs the model to try
  `memory_context` (tree browsing) before giving up.

### Post-Conversation Memory Extraction

After each substantive conversation (3+ human turns), a background task
automatically extracts domain facts, decisions, vocabulary, and lessons
from the conversation — without any user action or awareness.

The extraction pipeline:

1. **Strip artifacts** — tool results, code blocks, diffs, base64 blobs,
   and REWIND markers are removed.  Only the human/assistant discourse
   remains (~5-10% of original token count).
2. **Call extraction model** — the stripped conversation is sent to a
   lightweight service model via the `ServiceModelResolver`.  The model
   used depends on the active endpoint (Nova Lite for Bedrock, Flash
   Lite for Google, GPT-4.1-mini for OpenAI, Haiku for Anthropic).
   Existing memories are summarized in the prompt so the model avoids
   re-extracting known facts.
   The extraction prompt enforces five gates:
   1. **Next-session test** — would this be useful without today's context?
   2. **Self-containment** — no unresolved "the document" / "the system" references
   3. **Session artifact rejection** — code fixes, refactoring notes, CSS, test infrastructure
   4. **Tool meta-commentary** — descriptions of the AI tool itself
   5. **Career narrative** — personal branding, motivational content

   After extraction, a **structural quality gate** enforces:
   - Backtick-wrapped code identifiers (≥3 → reject)
   - Source file references (≥2 → reject)
   - CSS/layout property patterns → reject
   - Dangling references (≥2 → reject), length bounds, tag count cap (4)

3. **Deduplicate** — candidates are compared against the existing store
   using tag overlap + significant-word overlap.  Near-duplicates are
   filtered out.
4. **LLM-guided comparison** — for each surviving candidate, the system
   finds the top-5 most similar existing memories (by tag + word overlap)
   and asks a cheap service model to classify: **ADD** (genuinely new),
   **UPDATE** (supersedes/contradicts/consolidates an existing memory),
   or **NOOP** (semantic duplicate).  UPDATE replaces the target memory's
   content while preserving its ID, importance, and access history.
   Inspired by Mem0's two-phase extract→compare pipeline.
5. **Classify and save** — high-confidence extractions in most layers
   are auto-saved.  Only `decision` and `active_thread` go to the
   proposal queue (decisions are high-stakes; active threads go stale).

Project association is **structural, not textual** — the extraction
pipeline stamps `Memory.scope.project_paths` from the request context.
Memory content names domain concepts (documents, systems, APIs) but
does not redundantly embed "in the X project" in every fact.  The
extraction model is deliberately NOT told the project name — when it
was, it embedded the label in content despite instructions not to.
The conversation itself contains enough context for the model to name
specific documents, systems, and people organically.

### Auto-Promotion

Proposals are promoted to the active memory store automatically when
`memory_search` finds no active memories but a proposal matches the
query.  A search hit is strong evidence the knowledge is needed, so the
proposal is promoted on the spot and returned as a result.

The auto-save layer list includes architecture, negative_constraint,
preference, and process (in addition to lexicon and domain_context).
High-confidence extractions in these layers skip the proposal queue entirely.

### Service Model Resolver

Subsystems that need a cheap model call (memory extraction, future
summarization, classification) use `ServiceModelResolver`
(`app/services/model_resolver.py`) instead of hardcoding a provider.

Resolution order:
1. **Env var override** — `ZIYA_{CATEGORY}_MODEL` (e.g.
   `ZIYA_MEMORY_EXTRACTION_MODEL=us.amazon.nova-micro-v1:0`)
2. **Per-category endpoint override** — `ZIYA_{CATEGORY}_ENDPOINT`
   allows routing e.g. extraction through a local model while the
   primary model uses Bedrock
3. **Plugin config** — `ServiceModelProvider.get_service_model_config()`
4. **Endpoint-aware default** — picks the cheapest model for the
   active endpoint
5. **Bedrock fallback** — if the endpoint is unknown

Default lightweight models per endpoint:

| Endpoint | Default Service Model |
|---|---|
| bedrock | `us.amazon.nova-lite-v1:0` |
| google | `gemini-2.0-flash-lite` |
| openai | `gpt-4.1-mini` |
| anthropic | `claude-haiku-4-5-20251001` |
| local | the `ZIYA_LOCAL_MODEL` model (default `qwen2.5-coder:7b`) via the server at `ZIYA_LOCAL_MODEL_URL` — a local install has one model, so service calls share it |

**Configuration:**

| Variable | Default | Description |
|---|---|---|
| `ZIYA_MEMORY_EXTRACTION_MODEL` | (per-endpoint) | Override extraction model |
| `ZIYA_MEMORY_EXTRACTION_ENDPOINT` | (active endpoint) | Override extraction endpoint |
| `ZIYA_MEMORY_EXTRACTION_REGION` | `us-east-1` | AWS region (Bedrock only) |
| `ZIYA_LOCAL_MODEL_URL` | `http://localhost:11434` | Base URL of the local OpenAI-compatible server (`/v1` appended if missing) |