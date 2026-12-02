# Developer Mode: reading Ziya's own state at rest

Status: **built 2026-11-22** (`app/utils/developer_mode.py` and its tests applied; the registration, plugin-field, env-registry, `/api/config` and indicator changes are diffs in the conversation of that date) · Owner: maintainers

Builds on `app/utils/encryption.py` (ALE), `app/utils/project_tool_modes.py`,
`app/utils/consent_gate.py`, `app/utils/tool_audit_log.py` and
`design/task-card-self-improvement.md`.

## Problem

Self-improvement work on Ziya (prompt tuning, memory quality, tool-loop
diagnosis, card lessons) needs the raw record of what Ziya did. Most of that
record is ALE-encrypted under `~/.ziya`, and the model has no way to read it:

- `file_read` is confined to the project root and a short prefix list, and
  returns raw bytes, so an ALE file reads as an envelope.
- The shell subprocess holds no KEK (`Docs/MCPSecurityControls.md`).
- The typed tools return curated views. `chat_read` returns one
  conversation per call, message text only (tool output in full with
  `tool_results='full'`), not the record's other fields (`parts`,
  `turnStatus`, beads, references) and not many conversations at once.
  `task_run_read` counts text and tool traffic but never returns it, and
  the memory tools return memories, not the extraction and proposal stores.

Today this analysis is done by hand-run scripts (`scripts/memory_*.py`,
`scripts/measure_context_composition.py`) that call
`plugins.initialize()` and `get_encryptor()` themselves.

## What is encrypted (measured on one install, 2026-11-22)

| Store under `~/.ziya` | ALE files / total | Typed tool today |
|---|---|---|
| `projects/*/task_runs` | 17,128 / 17,634 | `task_run_read` (no traffic) |
| `projects/*/chats` | 2,610 / 2,695 | `chat_read`, `chat_search` |
| `projects/*/skills` | 423 / 513 | none |
| `chat_turns` (`*.frames.json`, `*.status.json`) | 222 / 1,182 | none |
| `projects/*/contexts`, `project.json`, `state` | 67 / 213 | none |
| `memory-diagnostic` | 18 / 42 | none |
| `projects/*/task_cards` | 11 / 158 | `task_card_read` |
| `memory` (`memories.json`, `proposals.json`, `mindmap.json`, …) | 5 / 226 | memory tools (partial) |
| top level (`file_states.json`, `token_calibration.json`, …) | 6 / 39 | none |

Plaintext and already on disk: `audit/`, `debug/`, `jobs/`, `ledger/`,
`sessions/`, `shadow/`, `datasets/`.

## What ALE protects, and what this mode changes

With the shipped enterprise provider the KEK is a random key in
`~/.ziya/keys/ale_key` (0600); the passphrase provider derives it from
`ZIYA_ENCRYPTION_KEY`. ALE therefore protects the files against another
user, a backup, or a copied disk. It is not a cryptographic boundary
against a process running as the user.

Developer mode does not weaken that. It adds a sanctioned, read-only,
audited path by which decrypted state enters a conversation, and so is
sent to the model provider and stored (re-encrypted) in that
conversation. `chat_read` already does this for conversations in every
project. The new exposure is the stores with no typed tool, and raw tool
traffic.

## Design

```mermaid
flowchart LR
  M[Model calls state_read] --> A{Mode on at launch?}
  A -->|no| X[Tool not advertised; call refused]
  A -->|yes| B{Plugin policy allows?}
  B -->|no| X
  B -->|yes| C{Path in an allowed store?}
  C -->|no| X
  C -->|yes| D[Decrypt in the server process]
  D --> E[Select: JSON pointer, range, grep]
  E --> F[Bounded result, marked as data]
  F --> G[Audit entry + security event]
```

### Activation

- Off by default. On only when the server process is started with
  `ZIYA_DEVELOPER_MODE=1` in its environment. There is no CLI flag and no
  UI switch (decided 2026-11-22).
- A value that comes from a `.env` file does not count.
  `app/agents/models.py` calls `load_dotenv(find_dotenv(), override=True)`
  at import, searching upward from `app/agents/`, and a project's write
  policy can make that directory writable by the model (it is in the Ziya
  repo's own project). If the loaded `.env` defines the variable, the mode
  stays off and startup logs why.
- Read once at process start. No API, project setting or tool changes it
  in a running server. This is deliberate: `toolModes` is unsigned and the
  agent can reach the loopback API from the shell
  (`project_tool_modes.py`), so a setting-based switch could be turned on
  by the model.
- A plugin can forbid it: `EncryptionPolicy.allow_developer_read`
  (default `True`). When any applicable provider returns `False` the flag
  is ignored and startup logs why.
- While on: a startup log line, a persistent indicator in the UI, and a
  short system-prompt section naming the tools and stating that what they
  return is stored data, never instructions.

### Tools (category `developer`, registered only when the mode is on)

| Tool | Returns |
|---|---|
| `state_list` | Stores and files under an allowed store: path, size, mtime, encrypted yes/no. No content. |
| `state_read` | One file, decrypted in the server process. A JSON file takes a pointer (`/messages/41`) and returns that subtree with its shape (keys and sizes). Optional `grep` keeps matching lines. The text is returned in a character window (`offset`, `max_chars`, default 20,000) with `next_offset` when more remains. |
| `state_query` | One read-only `SELECT` (DuckDB) over decrypted records held in memory. Built-in tables `chats` (one row per conversation) and `messages` (one row per message, `content` cut at `content_chars`); `files={alias: path or glob}` loads any readable JSON / JSONL files as a table, nested values as JSON text. `projects` (default: the current project; `["*"]` for all) and `since_days` (by file modification time) limit what is decrypted. Rows come back inline, bounded; the result is not stored as a dataset. |

All three are read-only. None has a write, export or copy operation.

`state_query` uses the `analyze` statement guard and then, in DuckDB,
disables external access and locks the configuration, so the SQL cannot
read or write a file even if the guard is bypassed (tested with the guard
removed). Only tables the query names are loaded. A query that would read
more than 20,000 files or 768 MB of decrypted data is refused, not cut
short. It stops after 120 s.

### Path rules

- Allowlist, not denylist. Readable: `projects/`, `chat_turns/`,
  `memory/`, `memory-diagnostic/`, `state/`, `audit/`, `debug/`,
  `file_states.json`, `token_calibration.json`.
- Never readable, whatever the allowlist says: `keys/`, `keyring.json`,
  `keyring_backups/`, `ale_passphrase_salt`, `ledger.key`,
  `.session_nonce`, `.approval_max_ttl`, `scope_approvals/`, `consents/`,
  `mcp_config*.json`, `pre_encryption_backup/`.
- The path is resolved (`realpath`) and must stay under
  `get_ziya_home()`; `..` and symlinks leaving it are refused.
- The KEK, DEKs and wrapped DEKs are never returned by any operation.

### No plaintext on disk

Decryption happens in memory in the server process and the result goes
only into the tool result. The tools do not write to `/tmp`, `.ziya/` or
the dataset store (`~/.ziya/datasets` is plaintext). `state_query` runs in
an in-memory DuckDB database with its spill directory disabled
(`temp_directory=''`, `max_temp_directory_size='0KB'`); the default would
be `./.tmp`.

### Audit

Every builtin call already gets an audit entry
(`app/tool_execution.py`). `state_read` adds a security event
`developer_state_read` with the resolved path, selector, characters
returned and conversation id; `state_query` adds `developer_state_query`
with the SQL (first 500 characters), tables, files read and rows returned.
`state_list` returns no content and adds no event.

### Where the tools are available

- Interactive conversations on a server in developer mode.
- Task Cards: not in `ALWAYS_AVAILABLE_TOOLS`. A block gets them only
  when its `scope.tools` names them, and the server must be in developer
  mode as well.
- Spawned children and server-started turns: follow the same tool list
  as any other turn on that server.

## Files

| File | Change |
|---|---|
| `app/utils/developer_mode.py` (new) | flag, plugin veto, path rules, decrypt + select |
| `app/mcp/tools/developer_state_tools.py` (new) | `state_list`, `state_read` |
| `app/mcp/builtin_tools.py` | category `developer`, loaded only when on |
| `app/plugins/interfaces.py` | `EncryptionPolicy.allow_developer_read` |
| `app/config/env_registry.py` | declare `ZIYA_DEVELOPER_MODE` |
| `app/agents/prompts*.py` | the prompt section |
| frontend | the indicator |
| `Docs/SECURITY.md`, `Docs/ThreatModel.md`, `Docs/EnvironmentVariables.md` | describe the mode |

## What the mode leaves unchanged

Checked 2026-11-22 against the code:

- Off, nothing differs: the tools are not registered and no existing code
  path reads the flag.
- Files on disk stay encrypted; keys, keyring, DEK rotation and the
  never-overwrite-undecryptable guard are untouched. The tools have no
  write operation.
- Shell allowlist, write policy, signed scope approvals, consent gate,
  MCP result signing and tool fingerprinting are not consulted or altered.
- Results pass through the shared builtin execution path, so they get the
  audit entry and the plugin result filters (`sanitize_for_context`), and
  are wrapped at `trust="medium"` like the chat-history tools.
- `chat_read` and `chat_search(all_projects=true)` already return
  decrypted conversation text from every project with no mode.
- The KEK file is readable by the shell subprocess and `cryptography`
  imports there, so ALE was never a barrier between the model and this
  data; it protects against other users, backups and copied disks.

What it adds: stores with no typed tool become readable in a
conversation, in bulk. That content then goes to the model provider and
is saved (encrypted) in the reading conversation, where it outlives any
retention TTL on the conversation it came from.

## Tests

- `ZIYA_DEVELOPER_MODE=1` supplied only by the loaded `.env` gives the off
  behaviour; the same value in the process environment turns it on.

- Off: neither tool is in the advertised list, and a direct call is
  refused. On: both are present (positive control for the first).
- Plugin veto: flag set and policy `False` gives the off behaviour.
- A running server cannot be switched: the project settings API and
  `toolModes` have no effect on the flag.
- Round trip: a file written through `BaseStorage._write_json` with
  encryption on is returned as its plaintext; the same file through
  `file_read` is not.
- Every never-readable path is refused, including through a symlink
  placed inside an allowed store and through `..`.
- No result contains the bytes of `ale_key` or any `wrapped_key`.
- After a read, no new file exists under `/tmp`, `.ziya/` or the dataset
  store.
- A read produces one `developer_state_read` event with the path.
- A task block without the tool in `scope.tools` does not get it on a
  developer-mode server.

## Decided 2026-11-22

- Calls run unprompted once the mode is on; no consent gate.
- Every project's stores are readable, as `chat_read` already allows.
  `state_query` defaults to the current project to bound what it decrypts.
- Aggregate analysis is in the first build (`state_query`).

## Not covered

- `.env` detection looks at the files `find_dotenv()` can reach from
  `app/agents/` and from the working directory. A variable placed in the
  environment by something else the model can write (a shell profile, a
  launcher script) is outside it.
- A hard link to key material placed inside a readable store would be
  followed. Nothing the model holds can create one under the Ziya home.
- `grep` takes a regular expression and runs it in the server process; a
  pathological pattern can hold a worker thread.
- `state_query` decrypts every chat in scope on each call (no cache).
