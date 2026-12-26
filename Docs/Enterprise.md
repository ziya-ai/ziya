# Ziya Enterprise & Internal Deployment Guide

This document describes the plugin system that allows enterprise and internal deployments to extend Ziya without modifying the core codebase, and the user-level customization options available to individuals on personal AWS accounts.

---

## Plugin System Overview

Ziya's plugin system loads environment-specific extensions at startup. Enterprise deployments ship a plugin package that registers providers into the core plugin registries. Community users see none of this — the defaults work out of the box.

### Activation

Enterprise plugins are loaded when `ZIYA_LOAD_INTERNAL_PLUGINS=1` is set. Ziya looks for a Python module named `plugins` or `internal.plugins` on the path and calls its `register()` function.

```bash
export ZIYA_LOAD_INTERNAL_PLUGINS=1
ziya
```

The `register()` function calls the core registration helpers:

```python
from app.plugins import (
    register_auth_provider,
    register_config_provider,
    register_registry_provider,
    register_data_retention_provider,
    register_shell_config_provider,
    register_service_model_provider,
)
```

---

## Provider Types

### AuthProvider

Controls how credentials are validated and how users are told to refresh them.

```python
from app.plugins.interfaces import AuthProvider

class MyAuthProvider(AuthProvider):
    provider_id = "my-org"
    priority = 10  # Higher = checked first

    def detect_environment(self) -> bool:
        """Return True if this provider should handle auth in the current environment."""
        return os.path.exists("/etc/my-org-marker")

    def check_credentials(self, profile_name=None, region=None) -> tuple[bool, str]:
        """Return (is_valid, message)."""
        ...

    def get_credential_help_message(self, error_context=None) -> str:
        """Human-readable instructions for refreshing credentials."""
        return "Run: my-org-login --profile default"

    def get_first_run_setup_help(self) -> str | None:
        """Setup instructions for a first run with NO credentials at all.

        Optional. Return None (the default) for the generic AWS text.
        """
        return "Run: my-org-login --create-profile"
```

Multiple auth providers can be registered. They are checked in priority order; the first whose `detect_environment()` returns `True` becomes active.

#### `get_first_run_setup_help()`

`get_credential_help_message()` answers "your credentials expired"; this answers "you have no credentials yet", which is a different instruction — on a fresh machine there is no profile to refresh. When any registered auth provider returns text, it replaces the AWS body of the first-run credential message (`app/utils/provider_detection.build_setup_help()`); otherwise the generic `aws configure` guidance is used.

Unlike the other methods this is resolved in **priority order without calling `detect_environment()`**, because that detection can itself depend on finding credentials — the case this text exists for.

---

### ConfigProvider

Provides environment-specific defaults and policy constraints.

```python
from app.plugins.interfaces import ConfigProvider

class MyConfigProvider(ConfigProvider):
    provider_id = "my-org"
    priority = 50

    def get_defaults(self) -> dict:
        return {
            "branding": {"edition": "MyOrg Internal"},
            "aws": {"region": "us-east-1"},
            "models": {"endpoint": "bedrock", "default_model": "sonnet4.0"},
        }

    def should_apply(self) -> bool:
        """Only apply when running under MyOrg auth."""
        from app.plugins import get_active_auth_provider
        return get_active_auth_provider().provider_id == "my-org"

    def get_allowed_endpoints(self) -> list[str] | None:
        """
        Restrict the model picker to specific endpoints.
        Return None to allow all endpoints (community default).
        Return ['bedrock'] to hide Google/Gemini from the UI.
        """
        return ["bedrock"]
```

#### `get_allowed_endpoints()`

When one or more active `ConfigProvider` implementations return a non-None list from `get_allowed_endpoints()`, the intersection of all such lists becomes the effective allowed set. Models from disallowed endpoints disappear from the model picker and cannot be selected via the API.

This is how enterprise deployments that want to restrict users to Bedrock hide the Google/Gemini and other endpoints.

#### The `local` endpoint and loopback

The allowlist controls where source code is *sent*. An inference server on the loopback interface (`localhost`, `127.0.0.0/8`, `::1`) sends it nowhere, so every local endpoint whose server is on the machine itself (`local-ollama`, `local-dwarfstar`, … — one per running server — plus the `local` alias) is added to a restricted list automatically: a `["bedrock"]` policy resolves to `["bedrock", "local", "local-dwarfstar"]` with DwarfStar running. A local server on any other host (a LAN inference box added via `ZIYA_LOCAL_MODEL_URL`) is a remote destination and stays subject to the list; name its endpoint id in `get_allowed_endpoints()` to permit it. Detection fails closed: an unparseable or hostless URL is not loopback.

To make `local` subject to the allowlist unconditionally — a deployment that forbids unvetted model weights, not only unvetted destinations — override `allows_loopback_local()` to return `False`. When several providers are active, any `False` wins. The default (and the behaviour of a provider written before the hook existed) is `True`.

```python
    def allows_loopback_local(self) -> bool:
        return False   # loopback servers are restricted like any other endpoint
```

#### Startup Enforcement

The endpoint policy is enforced at four levels:

1. **`--help`** — only allowed endpoints appear in the help text.
2. **Startup** — if `--endpoint` or `ZIYA_ENDPOINT` specifies a restricted endpoint, Ziya exits with a clear error before any model initialization.
3. **Runtime** — the model picker API and set-model API only return/accept models from allowed endpoints.
4. **First-run guidance** — the "no credentials found" message lists only permitted endpoints, so a Bedrock-only deployment never tells a user to set `ANTHROPIC_API_KEY`, and credential auto-selection will not switch to a restricted endpoint.

#### Developer Override

Set `ZIYA_ALLOW_ALL_ENDPOINTS=1` to bypass all endpoint restrictions. This is intended for plugin developers and internal testing only — it is not advertised to end users.

```bash
export ZIYA_ALLOW_ALL_ENDPOINTS=1
ziya --endpoint openai
```

---
#### `should_capture_audit_context()`

Returns `True` to make every MCP tool-audit entry include a **co-presence context snapshot** for forensic prompt-injection incident reconstruction (ASR NF-006/008). Default `False` — community deployments pay zero overhead and their audit entries are unchanged.

When enabled, each `~/.ziya/audit/tool_audit_<date>.jsonl` entry gains a `context` object:



### ServiceModelProvider

Enables built-in tool categories and configures the small specialized models that back them (e.g. Nova Web Grounding for web search).

```python
from app.plugins.interfaces import ServiceModelProvider

class MyServiceModelProvider(ServiceModelProvider):
    provider_id = "my-org-services"
    priority = 10

    def get_enabled_service_tools(self) -> set[str]:
        """
        Return builtin tool category names to force-enable.
        These are enabled even if the user has set ZIYA_ENABLE_<CATEGORY>=false.
        """
        return {"nova_grounding"}

    def get_service_model_config(self) -> dict:
        """
        Override service model configuration per category.
        Keys are category names, values are config dicts.
        """
        return {
            "nova_grounding": {
                "model": "nova-premier",   # Use the larger model
                "region": "us-east-1",
            }
        }
```

See the **Nova Web Grounding** section below for the concrete built-in implementation.

---

### Frontend Formatter Scripts (JavaScript)

ConfigProviders can inject JavaScript files into the frontend to customize tool output rendering. These scripts are loaded as `<script>` tags via the Jinja template and must follow specific rules to avoid fatal crashes.

#### How It Works

1. A `ConfigProvider.get_defaults()` returns a `frontend.formatters` list of script URLs
2. The server deduplicates and passes them to `index.html` as `formatter_scripts`
3. Each script is loaded as a `<script src="...">` tag after the inline `FormatterRegistry` initialization
4. Scripts register themselves by calling `window.FormatterRegistry.register(formatterObject)`

#### Script Requirements

**All formatter scripts MUST be wrapped in an IIFE** (Immediately Invoked Function Expression):

```javascript
;(function() {
    const MY_MAPPINGS = { /* ... */ };

    const myFormatter = {
        formatterId: 'my-org-formatter',
        priority: 100,
        canFormat(toolName) { return toolName in MY_MAPPINGS; },
        format(toolName, result, options) { /* ... */ },
        enhanceHeader(toolName, baseHeader, args) { return null; }
    };

    if (typeof window !== 'undefined' && window.FormatterRegistry) {
        window.FormatterRegistry.register(myFormatter);
    }
})();
```

**Why this is mandatory:** Browser script tags execute in the global scope. If a formatter script declares `const MY_VAR = ...` at the top level and the script is loaded twice (which happens due to browser caching, template re-rendering, or duplicate entries in the formatter list), the second evaluation throws:

```
SyntaxError: Identifier 'MY_VAR' has already been declared
```

This is a **parse-time error that cannot be caught** by `try-catch` or error boundaries. It kills the JavaScript execution context and crashes the entire application with a white screen. The IIFE wrapper scopes all `const`/`let` declarations to the function body, making double-loading harmless.

#### Build System Guidance

If your build pipeline compiles TypeScript formatters to JavaScript:

- **`tsc` with `--module None`** produces top-level declarations — you MUST post-process the output to wrap in an IIFE
- **`tsc` with `--module CommonJS`** produces `exports.xxx` assignments that fail silently in the browser — not usable without bundling
- **Recommended**: compile with `--module None` then wrap:

```python
# In your build script, after tsc compilation:
with open(output_js, 'r') as f:
    content = f.read()
if not content.strip().startswith('(function()'):
    content = f'(function() {{\n{content}\n}})();'
with open(output_js, 'w') as f:
    f.write(content)
```

#### Registration Deduplication

The `FormatterRegistry.register()` method deduplicates by `formatterId` — calling `register()` with the same `formatterId` twice is a no-op. This means double-loaded scripts that are properly IIFE-wrapped will safely re-register without side effects.

#### Debugging

If the app crashes with a white screen, check the browser console for `SyntaxError: Identifier ... has already been declared`. Run `getCrashLog()` in the console after reload to see persisted crash details including stack traces.

“Tool result unavailable; execution outcome unknown” means a tool display payload was missing or null. It does not establish whether the operation ran; inspect the saved conversation or execution audit before retrying a write.

`getCrashLog()` only holds errors JavaScript got to see. When the whole page dies (the renderer runs out of heap, the tab is discarded, the process is killed) no handler runs, so a flight recorder (`frontend/src/utils/flightRecorder.ts`) keeps a rolling trail in localStorage while the page is alive: JS heap, event-loop lag and long tasks every 5 s, and DOM size plus app gauges (`chat.*`, `runs.*`) every 60 s. The next page load reports any session that stopped without a clean `pagehide` as a `[RENDERER_DEATH]` or `[TAB_DISCARDED]` entry in `getCrashLog()`, and posts it to the server, which appends it to `~/.ziya/state/client_crashes.jsonl` (also served by `GET /api/debug/client-deaths`). A page reports its own previous session at once; it reports another tab only when that tab's heartbeat is more than 5 minutes old, since a tab that is still writing heartbeats is running. `flightStatus()` in the console shows the live trail and the current gauge values. The recorder is on by default; starting the server with `ZIYA_FLIGHT_RECORDER=false` turns it off for every page that server serves. The trail does not grow: each tab has two fixed-size rings (the last 3 minutes at 5 s, the last 90 minutes at 60 s) that are overwritten in place and removed by the next page load, `getCrashLog()` keeps the last 20 entries, and `client_crashes.jsonl` is cut back to its last 200 reports when it passes 2 MB. A browser quit that skips `pagehide` is reported too; the entry says so when several tabs stopped together.

A freeze the page recovers from (the UI stops responding, then carries on) throws nothing and kills nothing, so neither of the above sees it. A freeze watch (`frontend/src/utils/freezeWatch.ts`) probes once a second and, when a freeze ends, appends a `kind: "UI_FREEZE"` record to the same `client_crashes.jsonl`: whether the main thread was blocked, whether frames stopped while the page was visible, or whether the browser reported the page hidden while it had focus or input, and which window event (`resize`, `blur`, `focus`, `visibilitychange`) ended it. Run `freezeStatus()` in the console for the last two minutes of probes; it is still readable after the freeze has cleared.

An Apply that takes five seconds or more reports where the time went (`frontend/src/utils/applyTiming.ts`). The server logs one `SLOW_APPLY` warning and the same sentence is stored as a `kind: "APPLY_SLOW"` record in `client_crashes.jsonl`. It names the largest share of the wait: in the browser before the request was sent (a browser sends six requests at a time to one address, across all its tabs, and a request queued there never reaches the server log), sent but not yet picked up by the server, applying the diff, or recording the write on the conversation. The server's share comes from the `Server-Timing` header on the `/api/apply-changes` response; a handler that itself takes five seconds is logged by the server whether or not a page reports it. The report is written when the request finishes, not while it waits. A fast Apply stores and sends nothing, and the reports follow `ZIYA_FLIGHT_RECORDER`.

Common causes:
- Formatter JS not wrapped in IIFE
- Duplicate entries in `config['frontend']['formatters']` from the ConfigProvider
- Pre-compiled JS file used without IIFE wrapping (the build script's TSC path wraps automatically, but the pre-compiled copy path may not)

---

### DataRetentionProvider

Enforces organisation-specific data retention policies. When multiple providers register, the most restrictive (shortest) TTL per category wins.

```python
from app.plugins.interfaces import DataRetentionProvider, DataRetentionPolicy
from datetime import timedelta

class MyRetentionProvider(DataRetentionProvider):
    provider_id = "my-org"

    def get_retention_policy(self) -> DataRetentionPolicy:
        return DataRetentionPolicy(
            conversation_data_ttl=timedelta(hours=8),
            default_ttl=timedelta(days=30),
            policy_reason="MyOrg security policy v2.1",
        )
```

Available TTL categories: `conversation_data`, `context_cache`, `prompt_cache`, `tool_result`, `file_state`, `session_max`. A `default_ttl` applies to all categories that don't have an explicit override.

**Local override:** Set `ZIYA_RETENTION_OVERRIDE_DAYS=30` to guarantee at least 30 days of retention, even when a corporate plugin enforces a shorter TTL. This raises (never lowers) every TTL category to the specified minimum. The override is visible in the `/api/v1/retention-policy` endpoint and in the `policy_reason` field.

---

### FormatterProvider

Injects JavaScript into the frontend to provide custom rendering of tool results.

```python
from app.plugins.interfaces import FormatterProvider

class MyFormatterProvider(FormatterProvider):
    formatter_id = "my-org-formatter"
    priority = 10

    def get_formatter_code(self) -> str:
        """Return an ES module exporting a ToolFormatter object."""
        return """
        export default {
            formatterId: 'my-org-formatter',
            canFormat: (toolName, result) => toolName.startsWith('my_tool'),
            format: (toolName, result, args) => ({
                type: 'structured',
                content: result,
            }),
        };
        """
```

---

### ToolResultFilterProvider

Sanitizes tool results before they enter conversation context.  Filters strip
site-specific metadata bloat that wastes context-window tokens without adding
semantic value.  The core release ships general-purpose transforms (base64
document extraction, size cap); enterprise plugins register site-specific
filters via this interface.

Multiple providers can register.  They run in priority order (highest first);
each receives the output of the previous one, forming a filter chain.

```python
from app.plugins.interfaces import ToolResultFilterProvider
import re

_SECTION_ID_RE = re.compile(r'<!-- sectionId\s+[^>]*?-->')

class MyToolResultFilter(ToolResultFilterProvider):
    provider_id = "my-org"
    priority = 100

    def should_filter(self, tool_name: str) -> bool:
        """Only filter Quip tool responses."""
        return tool_name in {'QuipEditor', 'mcp_QuipEditor'}

    def filter_result(self, tool_name: str, result_text: str, args: dict) -> str:
        """Strip sectionId HTML comments from Quip responses."""
        return _SECTION_ID_RE.sub('', result_text)
```

Registration in `register()`:

```python
from app.plugins import register_tool_result_filter_provider
from .my_tool_filters import MyToolResultFilter
register_tool_result_filter_provider(MyToolResultFilter())
```

**How the sanitization pipeline works:**

Every tool result passes through `sanitize_for_context()` in
`app/utils/tool_result_sanitizer.py` before entering conversation context:

1. **Plugin filters** run first (this provider type)
2. **Base64 document extraction** — PDFs, DOCX, XLSX, PPTX, and legacy
   OLE2 documents encoded as base64 are decoded and text-extracted using
   `document_extractor.py`.  A 417KB base64 PDF blob becomes ~12KB of
   readable text — a ~47:1 reduction.
3. **Size cap** — `TOOL_RESULT_MAX_CHARS` (default 100,000; env var override)

**Why this matters:** A single Quip document read can embed thousands of
`<!-- sectionId temp:... -->` HTML comments — one on every element — adding
200K+ characters of metadata noise.  A WorkDocs PDF returns as an opaque
base64 blob that burns ~140K tokens the model cannot read.  Together these
can push a conversation from 400K tokens to over 1M tokens, triggering
request rejection.  The sanitizer eliminates this bloat while preserving
all semantic content.

**Editing is not affected:** Quip `sectionId` HTML comments are rendering
artifacts, not the mechanism QuipEditor uses for targeted edits.  Edit
operations use either `documentRange` (heading text matching) or structured
IDs from `returnSectionIds=true` — neither depends on HTML comments.

---

### ToolEnhancementProvider

Supplies supplemental description text for MCP tools to reduce parameter errors from models. Enhancements are appended to tool descriptions before they reach the LLM.

```python
class MyToolEnhancementProvider:
    provider_id = "my-org"

    def get_tool_enhancements(self) -> dict:
        """Return a dict mapping tool names to enhancement config."""
        return {
            "WorkspaceSearch": {
                "description_suffix": "\n<Rule>Use 'searchQuery' not 'query'</Rule>"
            },
            "RunShellCommand": {
                "description_suffix": "\nPrefer read-only commands."
            }
        }
```

Registration in `register()`:

```python
from app.plugins import register_tool_enhancement_provider
from .my_tool_enhancements import MyToolEnhancementProvider
register_tool_enhancement_provider(MyToolEnhancementProvider())
```

Enhancement priority (later overrides earlier for the same tool):

1. **Plugin providers** — enterprise-wide defaults via `register_tool_enhancement_provider()`
2. **MCP server config** — per-server `"tool_enhancements"` key in `mcp_config.json`
3. **User overrides** — `~/.ziya/tool_enhancements.json`

---

### CapabilityMetadataProvider

Tells the Bench where a skill or MCP server came from, and optionally where it
sits by default. Use it when a package manager installs capabilities in
bundles and users should be able to see, and move, a bundle as one thing.

    class MyCapabilityMetadataProvider:
        provider_id = "my-org"

        def describe(self, kind, name, path=None, config=None) -> dict:
            """kind is "skill" or "mcp"; path is a skill's directory when
            known; config is an MCP server's mcp_config.json entry."""
            if kind == "mcp" and (config or {}).get("registry_provider") == "my-registry":
                return {"groups": [["Platform Tools"]], "default": "ondemand"}
            if kind == "skill" and name in ("deploy", "rollback"):
                return {"groups": [["Platform Tools", "Release Skills"]], "default": None}
            return {"groups": [], "default": None}

Registration in `register()`:

    from app.plugins import register_capability_metadata_provider
    register_capability_metadata_provider(MyCapabilityMetadataProvider())

- `groups` is a list of paths, outermost first. Give several paths when more
  than one bundle ships the same item; the Bench files it under each.
- `default` is `"always"`, `"ondemand"`, `"off"` or `None` (keep the built-in
  rule: MCP servers on hand, discoverable skills within reach). It is only a
  default. A placement the user stored at any layer wins, and it applies to
  existing installs as soon as the provider is registered.
- Groups from several providers are merged; the first provider to name a
  default wins. A provider that raises is skipped.
- A skill no provider gives a group gets the open-core default, read from
  install records, `npx skills` lock files, linked checkouts and grouping
  folders (`app/utils/skill_groups.py`; see "Grouping by package" in
  `Skills.md`). A provider's groups replace that default for the skill.
- `describe` is called for every MCP server on each turn, so keep it cheap
  (cache whatever it reads from disk).
- A provider may also implement `requirements()`, returning what each bundle
  needs: `[{"kind": "mcp", "name": "jira-mcp", "group": ["Platform Tools"],
  "installable": True}]`. The Bench subtracts the servers already configured
  (matched on name or `service_id`, ignoring punctuation) and lists the rest
  under the board, by bundle, as "expects N MCP servers that are not
  configured in Ziya". Set `installable` when a registry can supply the
  server; those rows get a find action, and the others are marked "not in a
  registry". A row may also carry `note` (one line shown beside the name in
  place of that mark) and `config` (`{"command", "args", "env"}`: how the
  bundle starts the server). Ziya does not run a `config`. It checks that the
  command is on PATH or at its path and that the absolute paths among its
  arguments and environment values exist, marks the row "cannot start yet"
  with what is missing, and offers the entry to copy into `mcp_config.json`.
  Leave out a server that cannot run outside the client it was written for.

---

### AgentDefinitionProvider

Supplies packaged agent definitions: a prompt, context files, skills, MCP
servers, a tool list, permission rules and subagents. An agent runs as an
overlay on one conversation and is turned off by clearing one field on the
chat record (see `design/agent-overlay.md`).

    class MyAgentDefinitionProvider:
        provider_id = "my-org"

        def definitions(self) -> list:
            return [{"name": "release-helper", "package": "Platform Tools",
                     "prompt": "You help cut releases.",
                     "context_files": ["/abs/path/runbook.md"],
                     "skills": ["deploy"], "servers": ["jira-mcp"]}]

Register with `register_agent_definition_provider(...)`. Fields are those of
`app.models.agent_definition.AgentDefinition`; resolve any template tokens of
your own format before returning. `GET /api/v1/projects/{id}/agents` lists
them, `GET .../agents/import?name=` shows how one was imported, and
`PUT .../agents/active` turns one on or off for a conversation. While an
agent is on, `rules.shell_deny` and `rules.read_deny` (globs) refuse matching
shell commands and file reads, `tools` entries of the form `@server` or
`@server/tool` limit
MCP servers to those named, and each `startup` command runs once when the
agent is turned on. Set `install_root` to the package's directory: a
`shell_allow` rule whose script is under it is granted to the conversation
for `run_shell_command`. The baseline is Ziya's own policy: deny lists
subtract from it and allow lists add to it, so an allow list never refuses
anything the policy permits. `rules.write_allow` entries that are absolute
(`/dir/**` or a file path) are added for `file_write`; ones that would cover
the home directory are not. `mcp_allow` is not enforced: every tool of a
named server can be called.
`sops` names [Agent SOPs](Skills.md#agent-sops) (`<name>.sop.md`) to load in
full while the agent is on; when several roots hold the name, the copy under
`install_root` is used. A provider whose packages ship SOPs registers their
directories with `register_sop_root_provider(...)` (an object whose `roots()`
returns directories), which also lists those SOPs with the user's skills.
`subagents` cannot be dispatched yet. `model` is matched to a model on the
running endpoint by exact alias or model id
(`claude-opus-5.5` matches `opus5.5`); with no match the conversation's own
model is used.

---

### InfoProvider

Adds a section to `ziya --info` for diagnostics that only exist in one deployment (an internal registry endpoint, a company CLI on PATH). The core prints every registered section after the feature flags; a provider that raises is shown as a one-line `Error` row and the rest of `--info` still prints.

~~~python
from app.plugins.interfaces import InfoProvider, InfoSection

class MyRegistryInfo(InfoProvider):
    provider_id = "my-registry-info"

    def get_info_section(self, args) -> InfoSection | None:
        # args is the parsed CLI namespace (profile, region, endpoint, ...).
        # Bound any network call with a short timeout.
        return InfoSection("My Registry", [("API", "Accessible")])
~~~

Registration in `register()`:

~~~python
from app.plugins import register_info_provider
register_info_provider(MyRegistryInfo())
~~~

---

## Built-in Service Models

### Nova Web Grounding (`nova_grounding`)

Exposes Amazon Nova Web Grounding as a tool that the primary model (Claude, in most deployments) can call when it needs current web information. No external MCP server or API key required — uses the AWS Bedrock Converse API with the `nova_grounding` system tool.

**Default state**: enabled for all users (`enabled_by_default: True`).

**IAM requirement**: the AWS role must have `bedrock:InvokeTool` on  
`arn:aws:bedrock::*:system-tool/amazon.nova_grounding`.

**Environment variables**:

| Variable | Default | Description |
|---|---|---|
| `ZIYA_ENABLE_NOVA_GROUNDING` | `true` | Set to `false` to disable |
| `ZIYA_GROUNDING_MODEL` | `nova-2-lite` | `nova-2-lite` or `nova-premier` |
| `ZIYA_GROUNDING_REGION` | `us-east-1` | US regions only |

**Enterprise plugin registration** (one line in `register()`):

```python
from app.plugins.service_models import NovaGroundingProvider
register_service_model_provider(NovaGroundingProvider(region=region))
```

`NovaGroundingProvider` is a ready-to-use implementation of `ServiceModelProvider` shipped with the core package in `app/plugins/service_models.py`. Enterprise plugins instantiate and register it; they don't need to re-implement it.

**What the model sees**: When enabled, Claude sees a `nova_web_search` tool alongside its other tools and calls it autonomously when it determines current web information would improve its response.

---

## Registering the Complete Internal Plugin Set

Here is the canonical `register()` function pattern for an internal enterprise plugin:

```python
def register():
    from app.plugins import (
        register_auth_provider,
        register_config_provider,
        register_registry_provider,
        register_data_retention_provider,
        register_service_model_provider,
    )
    import os

    region = os.environ.get("AWS_REGION", "us-west-2")

    from .amazon_auth import EnterpriseAuthProvider
    register_auth_provider(EnterpriseAuthProvider())

    from .amazon_config import EnterpriseConfigProvider
    register_config_provider(EnterpriseConfigProvider())

    from .amazon_registry import EnterpriseRegistryProvider
    register_registry_provider(EnterpriseRegistryProvider(region=region))

    from .amazon_data_retention import EnterpriseDataRetentionProvider
    register_data_retention_provider(EnterpriseDataRetentionProvider())

    from app.plugins.service_models import NovaGroundingProvider
    register_service_model_provider(NovaGroundingProvider(region=region))
```

---

## User-Level Model Configuration

Individual users on personal AWS accounts can customize the model list without modifying any package files.

### `~/.ziya/models.json`

Create this file to restrict or extend the available models:

**Allowlist** (most common): show only the models you have enabled or budgeted for.

```json
{
  "allowed_models": ["sonnet4.0", "haiku-4.5", "nova-lite"]
}
```

The global model definitions (IDs, families, capabilities, token limits) are unchanged — you're only filtering which models appear in the UI and can be selected. Models not in the list simply don't appear.

**Custom inference profiles** (advanced): add models not in the global config, e.g. a provisioned throughput endpoint or a custom inference profile ARN.

```json
{
  "allowed_models": ["sonnet4.0", "my-throughput"],
  "bedrock": {
    "my-throughput": {
      "model_id": "arn:aws:bedrock:us-east-1:123456789012:inference-profile/my-profile",
      "family": "claude",
      "max_output_tokens": 64000,
      "supports_vision": true,
      "supports_context_caching": true
    }
  }
}
```

Both sections are optional. The file is loaded at server startup; restart Ziya after changes.

---

## Environment Variable Reference

| Variable | Default | Description |
|---|---|---|
| `ZIYA_LOAD_INTERNAL_PLUGINS` | unset | Set to `1` to load enterprise plugins |
| `ZIYA_ENABLE_NOVA_GROUNDING` | `true` | Enable/disable Nova web search tool |
| `ZIYA_GROUNDING_MODEL` | `nova-2-lite` | Nova model for web grounding |
| `ZIYA_GROUNDING_REGION` | `us-east-1` | AWS region for grounding calls |
| `ZIYA_ENABLE_<CATEGORY>` | varies | Override enabled state for any builtin tool category |
| `ZIYA_AUDIT_CONTEXT_SNAPSHOT` | `false` | Add a co-presence `context` snapshot (active memory ids + recent tool-result ids) to each tool-audit entry for forensic incident reconstruction (NF-006/008). Overrides the `should_capture_audit_context()` plugin policy when set. |
