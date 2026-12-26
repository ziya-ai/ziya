# Ziya MCP Security Controls

This document describes the security controls Ziya implements for MCP (Model Context Protocol) tool interactions. These controls address the threat categories identified by the Agent Tool Checker (ATC) framework.

## Architecture Context

Ziya operates as an **MCP client** that connects to MCP servers, and also hosts **built-in tools** that are exposed directly to the LLM. It does not itself expose an MCP server endpoint to external consumers.

The internal tool surface consists of:

| Server | Transport | Tools |
|---|---|---|
| `shell-server` | stdio (local) | `run_shell_command` |
| `time-server` | stdio (local) | `get_current_time` |
| Built-in tools | in-process | `file_read`, `file_write`, `file_list`, `ast_get_tree`, `ast_search`, `ast_references`, `list_architecture_shape_categories`, `search_architecture_shapes`, `get_architecture_diagram_template`, `nova_web_search`, `get_skill_details` |

External MCP servers (e.g., a company-internal tool server) are connected as configured by the user or enterprise plugin.

## Threat Mitigations

Tool-execution audit rows include `conversation_id` (full ID) and `tool_use_id`
(the executor's invocation ID), alongside the unchanged legacy `conv` prefix.
Callers without an invocation ID record null. Raised execution exceptions and
executor timeouts also produce rows (`error` and `timeout` respectively).
Hook vetoes, agent-rule refusals, unapproved consent decisions and approval
checks that fail closed produce `refused` rows with a diagnostic category,
not the approval's free-text answer. Their duration includes admission waiting.
Calls skipped because non-stop user feedback arrived before execution produce
`skipped` rows with zero execution duration. The feedback text is not copied
into the audit diagnostic. Explicit user stops produce `stopped`: before
dispatch, execution duration is zero; during a tool wait, the diagnostic
states that the execution outcome is unknown. This does not establish that
an external operation stopped or was rolled back. A stop after completion
keeps the recorded execution outcome. Task cancellation caught in the execution
section produces `cancelled` with an unknown execution outcome and is immediately
re-raised; an already-recorded outcome is not replaced. Cancellation during
pre-execution admission and generator closure are not covered by this handler.

### 1. Tool Poisoning

**Module:** `app/mcp/tool_guard.py` — `scan_tool_description()`

All tool descriptions are scanned for prompt-injection patterns before being exposed to the LLM. The scanner checks for:

- "Ignore previous instructions" variants
- System prompt override attempts (`system:`, `<system>`)
- Permission/safety bypass instructions
- Concealment directives ("do not mention", "pretend to be")
- Hidden HTML comments
- Excessively long descriptions (>4000 chars) that may hide instructions

**Warning severity (`classify_warnings()`):** Scanner warnings are split into two tiers. A concrete injection-pattern match (or homoglyph/mixed-script obfuscation) is **blocking** — the tool is dropped at connect time and re-authorization refuses it. The unusually-long-description heuristic is **advisory** — it is logged for human review but never, on its own, drops a tool or blocks re-authorization, since legitimately verbose tool docs routinely exceed 4000 chars.

**Module:** `app/mcp/response_validator.py`

Tool responses are validated for hidden character smuggling (Unicode zero-width characters, orphaned surrogates, bidi overrides, control characters) per SDO-183 guidelines.

Successful MCP responses exceeding 50 content blocks retain their first 49 blocks plus a leading truncation notice stating the original and omitted block counts. Responses at or below the limit are unchanged. This makes the limit visible; it does not retain omitted content or add a paging mechanism.

**ANSI Escape Handling:** ANSI escape sequences (color codes like `\x1b[91m`) from shell command output are always preserved through the sanitization pipeline. In CLI mode the terminal renders them natively as colored text. In server/web mode the frontend converts them to styled HTML `<span>` tags via the `ansiToHtml()` utility (`frontend/src/utils/ansiToHtml.ts`), supporting standard 4-bit, 256-color, and RGB truecolor SGR codes, as well as bold, italic, underline, and dim attributes. Non-SGR escape sequences (cursor movement, etc.) are stripped by the frontend converter. All other control character, hidden character, and bidi override stripping remains active.

### 2. Tool Overreach

**Module:** `app/mcp_servers/shell_server.py` — command allowlist and secure execution

The shell server maintains an allowlist of permitted commands (117 patterns). Commands not on the list are rejected before execution.

**Windows.** The shell tool does not run PowerShell or cmd.exe. Simple commands are started directly and compound ones through the `sh` of Git for Windows, whose `usr\bin` supplies the POSIX commands. The base allowlist therefore gains only native programs that exist as files, stand in for a POSIX entry Windows lacks and have no mutating mode: `where`, `tasklist`, `findstr`, `systeminfo` (`platform_allowed_commands` in `app/config/shell_config.py`). They are part of the privilege floor, so they need no signature. `powershell`, `pwsh`, `cmd` and `wsl` are not in it: each runs text the allowlist never parses, so granting one grants every command. An allowed command with no program on the host, which depends on the Git distribution, stays allowed but is left out of the tool description (`_missing_commands`).

The allowlist matches the command word. A quoted word is unquoted. An absolute path counts as its basename when it is the file PATH lookup picks, or an executable of that name in another PATH directory that the write policy does not let the model write (`/tmp/ls` is not `ls`). A word that is exactly `$P`, `${P}` or `"$P"` is judged as the command `P` names only when its value is certain: `P` is assigned once as a bare `P=word` joined by `;` or a newline, before any loop, branch, function or subshell, to a single literal word, and the command contains nothing that could reassign it (`read`, `printf -v`, `export`, `eval`, `IFS`, `${…=…}`). Any other expansion in the command word is refused, because an unset variable expands to nothing and the next word would run.

All subprocess calls use `shell=False`. The server parses shell features (pipes, `&&`/`||`/`;` chaining, environment variable and tilde expansion, glob patterns, and command substitution) in Python and orchestrates individual `subprocess.run(args_list, shell=False)` calls. This eliminates the risk of shell environment manipulation (PATH hijacking, LD_PRELOAD injection, malicious shell config files) and command injection.

**Module:** `app/mcp_servers/write_policy.py` — `ShellWriteChecker`

A second security layer after the allowlist catches output redirection, in-place edits (`sed -i`), destructive commands (`rm`, `mv` on project files), and interpreter escapes. Write operations are restricted to approved paths (`.ziya/`, `/tmp/`, configured patterns).

Relative write targets are judged against the directory the segment will actually run in, not blindly against the project root: the checker simulates each `cd` in the command (`cd /tmp && cp a b` writes `/tmp/b`; `cd ~ && cp x .ziya/y` writes into the *global* `~/.ziya`, and is refused). Only literal `cd` targets are modelled. After `cd $VAR`, `cd -`, or a `cd` inside a loop body / brace group the cwd is treated as unknown and any relative write target is refused — the denial says so, and an absolute path is the fix. Where control flow leaves the directory ambiguous (`cd x; …`, `a || cd x && …`, a `cd` inside a pipeline) the target must be permitted under every directory it could resolve to. Denials name the resolved path, e.g. `'cp b' blocked … (resolves to /path/to/project/b)`.

The checks run on the command a segment runs, not on its first word. A command is split on `;`, newlines, `&&`, `||` and `|`, so a loop or branch body arrives as `do cp a b` or `then rm x`. Shell keywords, `NAME=value` prefixes, `case` patterns and subshell parentheses are dropped first, and a command word given as a path is reduced to its base name (`/bin/cp` is `cp`). A `for` header is data and runs nothing. A command run by a wrapper (`time`, `timeout`, `xargs`, `find -exec`, `bash -c`) is not followed.

A variable in a write target is replaced by its value when the value is certain: a literal the command assigns once as a statement of its own, the words of the command's only `for` loop (read inside the loop body), or an environment variable the command never sets. Whatever is still an expansion after that (`$X` set after `&&` or by `read`, `${X:-y}`, `$1`, `$(cmd)`) has no value the checker can know. A target that starts with one is refused in every directory, since the expansion decides where the path is rooted. Later in a path it is judged as text, so `/tmp/out_$(date +%s).txt` is allowed and a value containing `../` is not caught.

The interpreter heuristics (`script_write_indicators`, `script_process_indicators`) only run on a segment whose first word is an allowed interpreter, so they depend on the whole `python3 -c "..."` / `node -e "..."` invocation reaching the checker as **one** segment. The checker therefore splits a command into lines only at *unquoted* newlines (`_split_unquoted_lines`); a newline inside a quoted script body is data. Splitting on every raw newline had two effects at once: a Python fragment like `if len(x)>1:` on a later line was read as a shell redirection to a file named `1:` (false positive), and — the serious half — the body lines lost their interpreter prefix, so `os.system(...)` or `shutil.rmtree(...)` placed after the first newline was never inspected at all. An unquoted newline still separates commands like `;`, so a write hidden after a heredoc terminator or on its own line is still judged. A quote left open at end-of-input is refused upstream by the allowlist gate (`is_command_allowed`) before the write checker runs; that refusal is load-bearing for this design.

**Module:** `app/mcp/client.py` — policy block detection

When the shell server rejects a command (BLOCKED or WRITE BLOCKED), the MCP client recognizes the rejection as a permanent policy violation and returns immediately without retrying. The error is tagged with `policy_block: True` so the streaming executor can provide clear feedback to the model indicating the command is permanently blocked and should not be reattempted.

**Module:** `app/mcp/tools/fileio.py` — path restrictions

The `file_write` tool enforces write policies through `WritePolicyManager`, restricting writes to project-configured approved paths.

**Unified shell/file_write write scope (`ZIYA_PROJECT_WRITE_PATHS`).** The `file_write` tool runs in the trusted parent process (which holds the KEK and can decrypt `project.json`), so it honors the project `writePolicy` unsigned. The shell subprocess cannot read the ALE-encrypted `project.json` (no KEK), so it historically fell back to the floor and refused shell writes (`cp`, `sed`, `>`) to project-policy paths that `file_write` already allowed — a confusing asymmetry. The parent now forwards the decrypted project write policy to the shell through a dedicated **non-gated** env channel, `ZIYA_PROJECT_WRITE_PATHS` (`app/config/scope_canonical.py`), which `WritePolicyManager.merge_env_overrides` folds into `safe_write_paths` (directory entries) and `allowed_write_patterns` (glob entries). This channel needs no root signature — it grants the shell exactly what the same unsigned policy already grants `file_write`, so it is consistency, not new trust. Forgery resistance does not rest on the signature gate: `MCPManager._apply_project_write_paths` **always sets-or-deletes** the key at spawn from a *throwaway* per-workspace `WritePolicyManager` (never the shared multi-project singleton), so a value hand-written into `mcp_config.json` is overwritten before the subprocess sees it, and only the `shell` server receives it. The genuinely-gated escalations (extra `ALLOW_COMMANDS`, `SAFE_WRITE_PATHS` beyond the floor, `YOLO_MODE`, git ops) remain signature-gated and unchanged.

### 3. Cross-Origin Escalation (Shadowing)

**Module:** `app/mcp/tool_guard.py` — `detect_shadowing()`

When external MCP servers connect, their tool names are checked against built-in tool names. If an external server tries to register a tool with the same name as a built-in (e.g., `file_read`), the collision is detected and the built-in version takes precedence.

### 4. Rug-Pull Detection

**Module:** `app/mcp/tool_guard.py` — `fingerprint_tools()`, `check_fingerprint_change()`

At connection time, each MCP server's tool definitions (names, descriptions, schemas) are fingerprinted with SHA-256. On reconnection, the fingerprint is compared to the baseline. Any change against a persisted, human-approved baseline quarantines the server — its tools are withheld from every prompt path — until an explicit, human-initiated re-authorization.

**Re-authorization (`reauthorize_server()`, `POST /api/mcp/reauthorize-server`):** Lifting a quarantine re-scans the mutated descriptions (which the connect-time scan skipped while quarantined). Advisory-only warnings (e.g. length) are accepted automatically; a blocking injection-pattern match refuses re-authorization and returns the per-tool reasons to the UI, which lists them and offers an explicit **"Re-authorize anyway"** override (`force=true`). All outcomes (clean, forced, refused, advisory-accepted) are logged server-side.

**Persistent, fingerprint-bound force-accept:** A forced override is durable, not session-scoped. `reauthorize_server(force=True)` records the accepted fingerprint to `~/.ziya/mcp_force_accepts.json`; on reconnection the connect-time scan keeps those blocking tools as long as the current fingerprint still equals the accepted one. This is deliberately narrower than marking the server `trusted` (which disables the scan entirely, forever, for all tools): the acceptance is bound to the exact descriptions the human reviewed. If the definitions mutate **again**, the fingerprint no longer matches, the force-accept no longer applies, and both the poisoning scan and rug-pull quarantine re-engage automatically — the override self-revokes on any later change. A subsequent clean (non-forced) re-authorization clears any prior force-accept.

**What changed, and who decides (`app/utils/mcp_update_policy.py`):** Beside the fingerprint, Ziya keeps a per-tool record of the approved definitions (`~/.ziya/mcp_tool_snapshots.json`), so a held server's drawer on the Bench lists the tools that were added, removed or changed. Each server has a setting in that drawer, *When this server's tools change*:

| Setting | What an update does |
|---|---|
| **Turn it off until I approve** (default) | The server is quarantined until you approve the new definitions. |
| **Keep it working when only wording changes** | An update that only rewords descriptions is approved for you and recorded: no tool added or removed, and every parameter's name, type, default and constraints as approved. The new text, parameter descriptions included, is scanned, and a match quarantines the server. Any other update quarantines it. Set per server only. |
| **Keep it working** | The update is approved for you and recorded. If a tool the update adds or changes matches an injection pattern, the server is quarantined as above. |

The wording setting compares parameter shapes, which snapshots written before it existed do not hold. Such a snapshot is completed the next time the server connects unchanged; a server that is already held has to be approved once first.

A description is text the model reads, so rewording is not harmless by nature: the wording setting relies on the injection scan for the new text, as *Keep it working* does, and differs from it in refusing new tools and new or changed parameters.

*Keep it working* can be set for one server or, for a server installed from a registry, for every server installed from that registry (the `registry_provider` recorded in `mcp_config.json` at install time). That is provenance, not a verified identity: MCP has no signed publisher. A per-server choice is tied to the command that starts the server; if the entry is pointed at a different command, the server goes back to asking. The choices are stored in `~/.ziya/mcp_update_policy.json`.

This is narrower than `"trusted": true`, which also disables the injection scan. Prefer it for servers that update often.

Every quarantine, approval and automatic approval is written to `~/.ziya/audit/security_<date>.jsonl` as `mcp_definitions_quarantined`, `mcp_definitions_reauthorized` or `mcp_definitions_followed`.

**How you are told:** the console prints one line per update, naming the tools it touched (`fetch (parameter wording)`), whether it was approved or held, and for a held one the reason and where to approve it. The Bench button shows the same: orange with the change and the reason while a server is held, blue for an hour after an update was approved for you.

**Not counted as a change:** a connect on which the server listed no tools (a failed or timed-out `tools/list`) records nothing and quarantines nothing. A server installed under a name the manager has not seen starts with no baseline, even if an earlier server used that name.

**Several Ziya processes:** the baseline file is shared by every process (the web server, `ziya task` runs). Each connect re-reads the server's baseline from disk and writes only that server's entry, and a quarantine is lifted in a process when another process has approved the same definitions.

**Version pinning** is not offered. Most servers are started through a launcher that updates them (`npx -y`, `uvx`, a toolbox shim), which Ziya does not control.

### Retained oversized text

Oversized text results keep the configured live model budget and a conversation-scoped
`tool_result_read` receipt. Display/saved previews use a separate bounded projection;
medium results remain complete in live context when the receipt fits. The retained source is processed text after existing
site filters and binary normalization, not original wire bytes; upstream MCP
validation limits still apply. Reader pages use character offsets with explicit
`next_offset` and `eof`, including for single-line JSON. Pages remain untrusted
and are not normalized or retained again.

Receipts survive saved server/browser tool blocks and CLI session history.
`show_document` user-only bodies and image/resource results are not captured.
Retention requires an available reader and verified encrypted storage; otherwise
no handle is claimed. A result that fits the live budget is then passed through
unchanged; one that is cut says it was not retained and gives its total size.
Task cards with a tool allowlist are always given the reader, so their oversized
results are retained the same way.
The reader is part of the **chat_history** category; disabling it stops new
capture. Existing conversation-data retention and deletion policy still apply.

### 5. Result Integrity

**Module:** `app/mcp/signing.py`

All MCP tool results are signed with HMAC-SHA256 using a per-session secret generated at startup. This prevents model hallucination of tool results — unsigned or incorrectly signed results are rejected.

### Retained-text storage and lifecycle

Oversized normalized text can be retained as immutable encrypted sidecars under
`~/.ziya/tool_results/`. Retention refuses to write unless `conversation_data`
ALE is enabled and its ciphertext decrypts correctly before any temporary file
is created. There is no plaintext fallback. The directory is server-only.
Calls into the store from the server's event loop run on a four-thread pool of
their own (`ziya-results`, listed by `/api/debug/threads`), so a wait for the
store's lock never takes a worker the rest of the server shares. The sweep
and the copy a fork or handoff takes hold that lock for one result at a time.

`tool_result_read` pages by character offset in the current server conversation
scope, returning `next_offset`, `eof`, `total_chars` and `sha256` outside the text.
Its serialized response is bounded, including JSON escaping. A handle alone
does not directly authorize another conversation to read it. Client-supplied
lineage and copied handles are continuity metadata, not an authentication
boundary against the local user or a caller able to forge chat records.
Forks inherit only handles
actually copied into the new transcript; handoffs snapshot existing results,
automatic handoffs included. An inherited result is a hard link to the stored
record plus a small encrypted reference naming the new owner, not a second
copy (a filesystem without hard links gets a re-encrypted copy). Inherited
results keep original creation/expiry, survive source deletion, and do not
grant access to later source results. Global chats and project moves keep their
conversation identity. CLI/task owners without a Chat also require their original
project scope. Chat/project/run deletion and the periodic sweep remove retained
text; policy expiry is checked on every read and reads never renew it. Deleting
a run refuses its results at once and removes the run's own copies; copies a
conversation holds are removed by the next sweep. A deleted conversation that
is synced back under the same id can retain new results; what was deleted
stays deleted. With no retention policy (for example
`ZIYA_RETENTION_OVERRIDE_DAYS=0`) retained text never expires: it is removed
only with its conversation, run or project. The sweep also removes empty owner
directories and deletion markers more than a day old. The sweep does not
decrypt stored text: each result has a small encrypted sidecar (`tr-<id>.meta`)
holding its owner, project, run, creation time and expiry, and the sweep reads
that. A result stored before sidecars existed is decrypted once, by the first
sweep, which writes its sidecar. If keys
are unavailable, reads fail closed and cleanup retries ciphertext on a later
sweep rather than deleting unreadable data. Project deletion records an opaque
deletion cutoff so ciphertext can be removed once keys return. Inheritance
failure does not block chat creation: `_retainedResultsInheritance` records
an unavailable status on the new chat/session instead. Filesystem failures during
deletion cleanup are logged without breaking the primary deletion; physical
removal is not guaranteed while that storage is unavailable.

The store is bounded. Each limit is in bytes and has an environment variable;
0 or less removes it.

| Limit | Default | Variable | When it is passed |
|---|---|---|---|
| One result | 8 MiB of text | `ZIYA_TOOL_RESULT_MAX_BYTES` | The head is kept. The receipt and every page say how many characters of how many were kept. |
| One conversation, run or CLI session | 256 MiB | `ZIYA_TOOL_RESULTS_OWNER_MAX_BYTES` | Its oldest results are evicted when a new one is retained. The new one is never evicted. |
| The whole store | 2 GiB | `ZIYA_TOOL_RESULTS_STORE_MAX_BYTES` | The periodic sweep (every 30 minutes) evicts the oldest results, from every owner that holds them. A result shared through hard links is counted once. |

`tool_result_read` on an evicted handle says the result was removed to keep the
store within its size limit and that the tool must be run again. Eviction
order is by file age and decrypts nothing. Between sweeps the store can exceed
its limit by what was retained since the last one. A backup tool that does not
preserve hard links stores each inherited result again.

### 6. Execution Tracking

**Module:** `app/mcp/security.py`

Each tool execution receives a cryptographic token (`ToolExecutionToken`) with a SHA-256 signature binding the tool name, arguments, conversation ID, and timestamp. Executions are tracked in a registry for verification.

### 7. Tool Execution Timeout

**Module:** `app/mcp/manager.py` — `_call_tool_with_timeout()`

Every MCP tool invocation is wrapped in `asyncio.wait_for()` with a configurable deadline. If an MCP server hangs (network issue, infinite loop, unresponsive process), the call is cancelled and a structured error is returned to the model instead of blocking the session indefinitely.

| Setting | Default | Description |
|---|---|---|
| `ZIYA_TOOL_TIMEOUT` | `120` (seconds) | Maximum time a single tool call may run before being cancelled |

The timeout applies uniformly to all tool execution paths: direct server calls, workspace-scoped instances, and the auto-routing fallback path. Dynamic tools (in-process) are not subject to this timeout as they run in the same event loop.

### 8. Permission Management

**Module:** `app/mcp/permissions.py`

Per-server and per-tool permissions can be set to `enabled` or `disabled`, giving users control over which MCP servers and tools are active.

### 9. Shell Privilege Escalation Gate

**Modules:** `app/mcp/shell_server.py` (`ShellServer.__init__`, `is_env_scope_authorized`, `strip_escalations`), `app/utils/ziya_approve.py` (`ziya-approve` CLI), `app/routes/mcp_routes.py` (`/shell-config`).

The shell server runs at a fixed **default floor** of privilege (a baseline set of
allowed commands, interpreters, and write paths). Any configuration that widens
privilege beyond that floor — additional `ALLOW_COMMANDS`, extra
`ALLOWED_INTERPRETERS`, broader write paths — is an **escalation** and is honored
only when backed by a valid root-minted Ed25519 signature (`ZIYA_SCOPE_SIG`) in
`~/.ziya/mcp_config.json`, produced out-of-process by `sudo ziya-approve`.

**The gate sits at subprocess spawn, not at the HTTP boundary.** When the shell
subprocess starts, `ShellServer.__init__` calls `is_env_scope_authorized(os.environ)`:

- If the signature verifies against the exact delta-from-floor of the spawn env,
  the escalation is honored.
- Otherwise `strip_escalations` clamps the env back to the floor — fail-closed.

Every privileged read afterward (command allow-list, interpreters, write policy,
git operations) consults the clamped scope, never raw `os.environ`.

**Why this is safe even though the local `/shell-config` endpoints are
unauthenticated.** The endpoints are untrusted by design. The threat model
assumes a local caller can POST arbitrary config (or simply edit
`mcp_config.json` directly) — neither yields privilege. An HTTP caller can
*request* an escalation, but:

1. The HTTP path cannot manufacture a `ZIYA_SCOPE_SIG`; only `sudo ziya-approve`
   (gated by the root key, outside the HTTP boundary) can.
2. Applying a config always **respawns** the subprocess via `restart_server`;
   it never mutates a running process's privileges in place. The respawn
   unconditionally re-runs the spawn gate against whatever env it is handed.
3. An unsigned escalation therefore spawns, fails verification, and is clamped
   to the floor — it never becomes executable.

A signing endpoint callable from the web UX was explicitly rejected: because the
local endpoints are unauthenticated, such an endpoint would be a **signing
oracle**, letting any local process or CSRF'd browser tab mint signatures and
collapsing the root-key gate. Authority must originate outside the HTTP boundary.

**Two acceptance paths: durable and ephemeral.** "Ephemeral" (how long a grant
lives) and "unsigned" (whether an escalation is honored) are orthogonal. Every
honored escalation — durable or ephemeral — must trace to a trust anchor; the
only thing that varies is the *lifetime of the signed artifact*. The spawn gate
honors a delta if it is backed by **either**:

1. **Durable signature** (`ZIYA_SCOPE_SIG` in `~/.ziya/mcp_config.json`, minted
   by `sudo ziya-approve`). Persists across restarts until the config changes.
   Surfaced in the UI as **Save** + `sudo ziya-approve` + restart.

2. **Session grant** (`ZIYA_SESSION_GRANT`, minted by `sudo ziya-approve
   --session`, bound to a per-server-start nonce `ZIYA_SESSION_NONCE`). The
   ephemeral *runtime-consent* tier: alive only for the current server start,
   automatically void on the next cold start (the nonce rotates), and **never
   written to the durable config**. Surfaced as **Apply (this session)** +
   `sudo ziya-approve --session` + **Apply now**.

There is still no ephemeral-*unsigned* escalation: the session grant is itself a
root-signed artifact, so the gate's invariant ("honored ⇒ signed by a trust
anchor") is preserved. The session grant carries its own escalation *delta*; the
manager injects those values into the spawn env and the subprocess re-derives the
delta and re-verifies the signature over it. If the (untrusted) manager injected
anything beyond what was signed, the re-derived delta would be a superset, the
signature would not match, and the env clamps to the floor — so injection cannot
widen scope. This is why the ephemeral path needs no durable config write at all.

**Ephemerality without an on-disk lifecycle.** The server-start nonce is minted
in `MCPManager.__init__` and held in the long-lived manager process. A grant
bound to nonce *N* survives a *shell-subprocess* restart (how the grant is
applied) but is dead the instant a *server* restart mints nonce *N+1*. "This
session only, gone on cold start" is therefore a nonce comparison, not a
session-file with expiry/teardown to get wrong. Transient staging files
(`pending_session_shell.json`, `session_grant_shell.json`) are cleared on
successful apply, on explicit discard, and on a superseding durable Save.
"Successful apply" requires both an advisory verification of the grant against
the manager's current nonce/trust anchors AND a successful shell restart; any
refusal leaves the staged files intact for retry, with a message naming the
reason (stale nonce, another server owning the nonce file, malformed record).
`ziya-approve --session` additionally runs a mint-time delivery preflight: it
warns when the running server's start time (the `.session_nonce` mtime)
predates the installed grant-delivery code — a server running stale in-memory
modules cannot forward the grant at spawn — and when multiple live servers
share the single-slot nonce file (last writer wins; grants aimed at any other
server fail the nonce check silently).

The nonce file, the pending request and the grant all live in the Ziya home:
`ZIYA_HOME` when it is set, otherwise `~/.ziya`. The server, the session-grant
routes and `ziya-approve` resolve it the same way, so a process started with
its own `ZIYA_HOME` (a test run, a second install) has its own nonce and does
not replace the running server's.

**The provider seam (pluggable trust anchors).** A session grant is honored only
if signed by a key the subprocess trusts. The grant record carries a `provider`
field; verification dispatches to that provider's anchor. This makes the consent
*mechanism* pluggable without changing the gate:

| Provider | Trust anchor | Friction | Availability |
|---|---|---|---|
| `os-credential` (default) | root Ed25519 key (sudo) | one credential prompt | everywhere, incl. pip-installed / headless / remote |
| `biometric` (future) | Secure-Enclave key | Touch ID tap | requires a signed `.app` bundle (not pip) |
| `remote-reauth` (future) | identity-provider key | SSO / re-auth | cloud dev desktops |
| `cli-ephemeral` | per-process in-memory Ed25519 key (generated at `MCPManager.__init__`, never on disk); mint call reachable only from the interactive `/shell` TTY-stdin handler | zero (a human keystroke *is* the gate) | the `ziya chat` CLI only — not the web UI |
| `bypass` | none (honor record unconditionally) | zero | explicit, owned risk |

The default provider is "lighter **artifact**, same **proof**": the grant
auto-expires and never touches the durable config, but it is still gated by the
same root credential prompt. Cheaper *proof* requires a provider that installs a
different anchor. **Which providers the subprocess accepts is itself durable
root-signed config** (with one deliberate exception — `cli-ephemeral`, below) —
it is the subprocess's trust-anchor list. Flipping to the
`bypass` provider is adding a "trust everyone" anchor, so it must require the root
key; otherwise an unauthenticated local caller could simply select `bypass` and
re-open the escalation hole. Provider *selection* lives at the durable-trust tier;
only the per-session *grant* flows through the lightweight path.

### Windows: the elevation boundary in place of `sudo`

Windows has no `sudo` and no second UID for the same person, so the wall that
root provides on macOS and Linux is the elevation boundary there. Signatures,
the verifier and the fail-closed floor are the same on every OS.

| | macOS / Linux | Windows |
|---|---|---|
| Signing key | `/etc/ziya/approve_ed25519`, `root:root 0600` | `<Program Files>\Ziya\approve_ed25519`, SYSTEM and Administrators only |
| Public key | `/etc/ziya/approve_ed25519.pub` | `<Program Files>\Ziya\approve_ed25519.pub`, read-only to Users |
| One-time setup | `ziya-approve --provision` (asks for sudo) | `ziya-approve --provision` |
| Approve | `ziya-approve …` (asks for sudo) | `ziya-approve …` |
| `--yes` | honored (still behind `sudo`) | not honored |

Run unelevated, `ziya-approve` asks Windows for elevation (a User Account
Control prompt) and runs the approval in the elevated window, where the delta is
shown and confirmed. Accepting the prompt alone signs nothing. Every message and
UI element that names the command gets it from `approve_command()` in
`app/config/scope_canonical.py` (the Shell Configuration dialog reads it as
`approveCommand` from `GET /api/mcp/shell-config`), so a Windows user is never
shown a `sudo` line.

On Windows the wall exists only under conditions the verifier checks, from its
own process, each time it verifies (`windows_gate_status`). When one fails no
signature is honored, the shell runs at the floor, and `ziya-approve` names the
failed condition before it asks for elevation:

1. **The verifier cannot read the signing key.** It can when Ziya was started
   elevated, when User Account Control is off, or when the key's permissions
   were widened.
2. **The verifier cannot rewrite the public key or add a file beside it.**
3. **For an administrator account, elevating asks a human every time on the
   secure desktop:** User Account Control at "Always notify"
   (`ConsentPromptBehaviorAdmin` 1 or 2), or Administrator protection. The
   Windows default level is refused: it elevates Windows' own programs without
   asking, which lets an unelevated process become elevated with no prompt. A
   standard account is not held to this; it has no administrator token to
   elevate into, and its prompt asks for another account's credentials.

The key folder is read from the registry (HKLM), not from `%ProgramFiles%`: a
server's configured `env` is laid over the inherited environment at spawn, so a
path built from an environment variable could be pointed at a folder the agent
wrote. It is under Program Files rather than ProgramData because a standard user
cannot create entries there, so a public key cannot be planted before an
administrator provisions one. A key named by `ZIYA_APPROVE_PUBKEY` in the
server's own environment is not gated, as on other platforms.

**Limits.** Microsoft does not service same-account User Account Control as a
security boundary, at any level. A standard account that elevates with a
separate administrator's credentials, or Administrator protection, is the
configuration equivalent to the root wall; "Always notify" on an administrator
account is a human gate with that caveat. The Windows path has been tested with
the OS probes replaced (`tests/test_windows_approval_gate.py`); it has not yet
been exercised on a Windows machine.

### `cli-ephemeral`: a deliberate deviation for the interactive CLI (ASR F-004/F-007)

The `cli-ephemeral` provider is accepted by the subprocess **unconditionally** —
it is *not* behind the root-signed accepted-provider gate described above. This
is a conscious deviation from the "provider selection is durable-signed config"
rule, made because the interactive `ziya chat` CLI has no sudo-unreadable key
and we do not want a signing ceremony on every `/shell add`. It is safe only
because two properties replace the root anchor, and it is scoped to the CLI
alone (the web UI never mints or accepts `cli-ephemeral`):

1. **Process-isolation secrecy (the anchor).** The signing key is an Ed25519
   keypair generated in `MCPManager.__init__`, held only in the CLI process's
   memory, and never written to disk or env. Only the base64 *public* half is
   injected into the shell subprocess at spawn (`ZIYA_EPHEMERAL_PUBKEY`). The
   agent runs *inside* the sandboxed subprocess and cannot read the parent CLI's
   heap — so it cannot obtain the private key. This is the CLI analog of the
   GUI's sudo-unreadable key: unreadable by process isolation rather than file
   perms.
2. **Mint-path provenance (the gate).** `mint_shell_session_grant` is called
   only from `_restart_shell_server` ← `cmd_shell` ← prompt_toolkit TTY stdin.
   No model-output path reaches it (verified: `ask()` never calls the REPL
   command parser). "A human typed `/shell add`" is therefore observable at the
   mint site even though the subprocess cannot observe it directly.

**Residual risk (owned):** any local actor able to set the subprocess's env or
call `restart_server` in-process could mint a grant — but such an actor already
has user-level code execution and would bypass the MCP gate entirely by running
the command directly. The gate exists to stop the in-band model, which
structurally cannot reach the mint path. Replay is bound by the server-start
nonce; forgery fails signature against the per-process public key.

**Task-card scope approvals are a separate, durable-only path.** Signing a task
card's scope (`ziya-approve --task/--block`, `--cli-task`) uses a different store
(`~/.ziya/scope_approvals/`, keyed by `task_id` + `scope_hash`) and a different
runtime gate (`scope_approvals.is_scope_authorized`, enforced in the task
executor). It shares only the root key and canonical encoding with the shell
gate. Task-card approvals are deliberately durable-only — they bind to a stable
`scope_hash`, not a server-start nonce — and have no ephemeral equivalent.

The signature-status banner is computed strictly from the on-disk config (the
bytes `ziya-approve` signs and the subprocess re-verifies), never from a merged
in-memory view, so the UI can never advertise an escalation the signer cannot see
or the subprocess would clamp.

### 10. Registry-Supplied Command Injection

**Module:** `app/mcp/registry/command_policy.py`

A registry API response is **not a trust boundary**. The registries Ziya ships
with are community-published, so a listing can be authored by anyone. Three
distinct sinks consume registry-supplied strings:

| Sink | What the registry controls | Guard |
|---|---|---|
| Install argv | the whole `[executable] + args` (enterprise providers) | `validate_install_argv()` |
| Package identifier | one value inside an argv Ziya builds — `['pip','install',<id>]`, `['npx','-y',<id>]` | `validate_package_identifier()` |
| Run command | `config_entries['command']`, persisted to `mcp_config.json` and re-executed on every server start | `validate_run_command()` |

The run sink is the most consequential: it is **persistent** code execution, not
a one-time install.

**`validate_run_command()`** — argv[0] must be a bare allowlisted launcher
(`npx`, `node`, `python`, `python3`, `uv`, `uvx`, `docker`), an absolute path
resolving inside the service's own installation directory, or a BuilderToolbox
tool that really resolves to a file under `~/.toolbox/bin` (on Windows, found
through its `.exe`, `.cmd` or `.bat` suffix). A relative path
whose basename is allowlisted (`../../tmp/evil/npx`) is refused, because the
manager hands the value to `subprocess` verbatim and resolves it against Ziya's
cwd at every start. Registry-supplied run *args* are filtered against
per-launcher code-execution flags (`python -c`, `node -e/--eval/-p`, and
docker's `-v/--mount/--privileged/--network`): `python3` is a legitimate
launcher, but a persisted `python3 -c <payload>` is durable RCE. On Windows the
filter reads `python.exe` as `python`, for a toolbox tool and for an
interpreter inside the installation directory alike.

**Windows batch launchers.** On Windows `npx`, `npm` and many toolbox commands
are `.cmd` files. Windows runs those through `cmd.exe`, which parses their
arguments as part of a command line, so an argument such as `pkg&calc` would
run `calc`. An argument bound for a `.cmd` or `.bat` file is refused when it
contains `"`, `%`, `&`, `<`, `>`, `^`, `|` or a newline (`spawn_command` in
`app/utils/process_utils.py`). This applies when an MCP server is started,
when a registry install step runs, and when `npm install` is run for a
registry package. A server refused this way is not started, and its details
give the reason and the position of the argument (not its value). The same
argument is passed unchanged to an `.exe`, so pointing `command` at `node` and
the script path is the way to keep such an argument.

**`validate_install_argv()`** — argv[0] must be a **bare-name** allowlisted
package manager. A path-qualified `/tmp/evil/pip` is refused even though its
basename is allowlisted, because `subprocess` executes the path, not the
basename. Args are filtered for per-installer source-redirection flags
(`-i`, `--index-url`, `--extra-index-url`, `--find-links`, `--trusted-host`
for pip; `--registry`, `--userconfig` for npm; `--default-index` for uv), for
URLs, and for absolute paths.

**`validate_package_identifier()`** — a fixed argv[0] is not sufficient when
the registry still supplies the package name, because both installers accept a
*source* in the position Ziya treats as a name: pip honours a PEP 508 direct
reference (`pkg @ https://host/x.tar.gz`) and npm accepts a bare URL or git
spec. The identifier must not contain whitespace or `://`, must not begin with
`-` (which would land in a flag position), `/`, `.` or `~`, and must not
contain `..`. Legitimate shapes — `@scope/name`, `name==1.2.3`,
`name[extra]`, `ghcr.io/org/img:tag` — all pass.

`docker` is deliberately allowlisted for **run** but not for **install**: the
run argv is built by `InstallationHelper.setup_docker_container()` as a fixed
`['docker','run','-i','--rm',<image>]`, whereas no flag denylist meaningfully
constrains a registry-supplied `docker run -v /:/host …`.

Environment variables from a registry response are filtered before they are
persisted: keys that would hijack a future subprocess start (`LD_PRELOAD`,
`DYLD_INSERT_LIBRARIES`, `PYTHONPATH`, `PATH`, `NODE_OPTIONS`, `BASH_ENV`)
are dropped, and the parent's own secret-bearing variables are never inherited
by an MCP subprocess (`app/mcp/client.py`, `_MCP_ENV_DENY_PREFIXES`).

Installs are recorded in the security audit trail as `mcp_server_installed`,
since an install writes a command that runs on every subsequent start.

See `Docs/MCPRegistryTrust.md` for the shared-responsibility boundary these
controls sit inside — what Ziya constrains, and what remains the operator's
decision.

## ATC Self-Scan

The test suite `tests/test_atc_self_scan.py` performs an equivalent scan to the ATC CLI against all internal tools:

```bash
python -m pytest tests/test_atc_self_scan.py -v -s 2>&1 | tee atc_scan_results.txt
```

This produces a report covering all four ATC threat categories and can be submitted as a compliance artifact.

## Test Coverage

| Test File | What It Tests |
|---|---|
| `tests/test_tool_guard.py` | Injection scanning, shadowing detection, fingerprinting |
| `tests/test_atc_self_scan.py` | Full ATC-equivalent scan of all internal tools |
| `tests/test_mcp_security.py` | Execution tokens, registry, signature verification |
| `tests/test_signing.py` | HMAC signing and verification of tool results |
| `tests/test_response_validator.py` | Hidden character stripping, response schema validation |
| `tests/test_mcp_client_retry.py` | Retry logic: policy blocks not retried, transient errors retried |
| `tests/test_mcp_client_timeout.py` | Timeout alignment: tool-requested timeouts honoured by MCP client |
| `tests/test_mcp_tool_timeout.py` | Manager-level tool timeout: default, env override, tool-param extension, error format |
| `tests/test_registry_command_policy.py` | Run/install executable allowlists, bare-name rule, run-arg code-exec flags, package-identifier shapes |
| `tests/test_registry_provider_command_gate.py` | Every provider's `config_entries['command']` routes through the gate |
| `tests/test_net_guard.py` | Outbound URL scheme + internal-range validation (shared by remote MCP and the fetched-PDF sink) |
| `tests/test_mcp_remote_url_validation.py` | `_connect_remote` refuses non-http(s) and internal-literal URLs before building a transport |

## Tool Execution Timeout Chain

The MCP client and manager select a tool deadline in this order: explicit `timeout`, a positive `shell_timeout_secs` task default for `run_shell_command`, then the selected tool's advertised schema default. Their existing margins are ten and fifteen seconds respectively, without shortening their configured minimum waits. For a shell task grant, the streaming executor already extends its own guard by thirty seconds. This selection does not authorize a grant or change command runtime limits.

Four layers of timeouts protect tool execution. They are ordered so that inner layers fire before outer layers, producing the most descriptive error possible:

| Layer | Default | Env Var | Description |
|---|---|---|---|
| Shell server (`subprocess.run`) | 30s | `COMMAND_TIMEOUT` | Kills the actual shell process. Model can request up to `MAX_COMMAND_TIMEOUT` (300s) via the `timeout` tool parameter. |
| MCP client (`readline`) | 30s | — | Waits for the shell server's JSON-RPC response. Automatically extended to `tool_timeout + 10s` when the tool call includes a `timeout` argument. |
| MCP manager (`asyncio.wait_for`) | 120s | `ZIYA_TOOL_TIMEOUT` | Guards every `call_tool()` invocation — covers CLI, server, and streaming paths. When the tool's arguments include a `timeout` key, the effective timeout is `max(ZIYA_TOOL_TIMEOUT, tool_timeout + 15s)` so inner layers fire first. |
| Streaming tool executor (`asyncio.wait_for`) | 300s | `TOOL_EXEC_TIMEOUT` | Outermost guard wrapping the entire tool execution cycle in the streaming path (includes argument normalization, signing, etc.). |

The buffer between each layer ensures that the innermost timeout fires first. For example, a shell command with `timeout=200`:
- Shell server kills the process at 200s
- MCP client readline waits 210s (200+10)
- MCP manager waits 215s (200+15)
- Streaming executor waits 300s

This produces a clean "Command timed out after 200 seconds" error from the shell server rather than a generic timeout from an outer layer.
