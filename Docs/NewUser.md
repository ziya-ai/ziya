# Getting Started with Ziya

## Prerequisites

- Python 3.10 – 3.14
- AWS credentials with Bedrock access (or a Google API key for Gemini)

---

## Installation

```bash
pip install ziya
```

Or with pipx (recommended):

```bash
pipx install ziya
```

### Optional rendering dependencies

Everything the browser renders inline (Mermaid, Graphviz, Vega-Lite, Plotly,
DrawIO, packet and timing diagrams, KaTeX, …) works with no extra install.
Two things are too big for pip to install, and one command adds both:

```bash
ziya-install-extras            # prints the plan, asks, then installs
ziya-install-extras --dry-run  # just show the plan
```

| Capability | What it needs | Installer target |
|---|---|---|
| The model **looking at** its own rendered diagram (`render_diagram`), PDF export, and frozen diagram artifacts in task runs | A Chromium build for Playwright (~150 MB, no sudo; Linux needs glibc ≥ 2.28) | `--browser` |
| Server-side LaTeX diagrams — circuit schematics (circuitikz), chemical structures (chemfig), pgfplots, TikZ, proof and syntax trees | A TeX distribution plus a handful of TeX Live packages | `--latex` |

Nothing is installed silently: the script prints every package before it runs
and waits for a yes. On macOS it uses Homebrew for BasicTeX and will tell you
if Homebrew itself is missing rather than install it for you (`tlmgr` then
needs sudo). On Linux it runs the official TeX Live installer into `~/texlive`
— no sudo — and tells you the one `PATH` line to add. Restart Ziya
afterwards. The startup banner lists whichever of these is still missing.

Four smaller extras pip-install into Ziya's own interpreter and are part of
the default run: `--data` (DuckDB, for the `analyze` tool), `--stats`
(statsmodels), `--memory` (onnxruntime, for semantic memory search on
endpoints other than Bedrock) and, on macOS, `--drag` (the native drag
helper). Use a flag to install just one. `--memory` is left out, with the
reason printed, where onnxruntime publishes no wheel: glibc older than 2.27
(Amazon Linux 2), Intel macOS on Python 3.14, and macOS 13 on Python 3.14.
Memory search is keyword-only there. When everything is already present the installer prints a
single "already installed" line.

**Upgrades.** Ziya remembers which extras you installed
(`~/.ziya/extras_state.json`). Each Playwright release pins a different
Chromium build, so after `pip install -U ziya` an installed browser can stop
matching; at startup Ziya re-installs any extra you had opted into that has
gone missing and needs no sudo (browser, data, stats, drag), and logs a line
saying so. Launchers that make a fresh venv per version lose every
pip extra on upgrade; Ziya looks in the previous version's venv for what you
had and carries it over. TeX on macOS needs sudo, so it is only announced.
Extras you never installed are never installed for you, only listed. Set
`ZIYA_EXTRAS_AUTO_REFRESH=0` to turn the automatic refresh off. The System
Information page (⚙️ → System Info) shows each extra's state, flags the ones
new in this version, and has an Install button for the ones the server can
add itself; the rest show the command to paste.

Without the Chromium build the `render_diagram` tool is simply not offered to
the model; nothing else is affected. PCAP analysis needs nothing extra —
scapy ships with Ziya and reads capture files without libpcap.
Without TeX, a LaTeX-family diagram reports exactly which packages are
missing and the `tlmgr` command that installs them.

---

## Quick Start

Navigate to your project directory and run:

```bash
cd /path/to/your/project
ziya
```

Open `http://localhost:6969` in your browser.

**Started in your home directory?** A new terminal opens there (on Windows,
`C:\Users\<name>`), so a first `ziya` without the `cd` has your home directory
as its startup directory. Ziya does not turn that into a project on its own.
If you are working on existing code or data, the first-run dialog asks you to
choose the top-level folder of that project (for code, the repository root).
If you are starting something new, it offers to create a project folder
(`~/ziya-projects/my-project`, which you can edit). You can still root a project at your home directory: the file tree
is then slow to scan, and code indexing is switched off for it. A project has
one root directory; folders outside it can be added later with **Add Path** in
the file browser and their files used as context.

**Started in a subdirectory of a repository?** The first-run dialog offers a
project at the repository root as its one-click choice, so Ziya sees all of the
code, and still lets you root the project where you started.

The same advice is given for a folder you pick in the first-run dialog's
browser, and for the path you type or browse to under **Manage Projects →
Create New Project**: a too-broad folder is created only after its warning, and
a folder inside a repository comes with the offer of the repository root.

**Running Ziya on a remote machine** (a dev box you ssh into)? Ziya listens on
that machine's `127.0.0.1`, so `localhost:6969` in your own browser reaches
nothing until you tunnel to it — from your own computer, `ssh -L
6969:localhost:6969 user@remote-host`, then open `http://localhost:6969`
locally. Ziya prints a prominent reminder with that exact line when it detects
it is starting on a remote or headless host; set `ZIYA_TUNNELED=1` in the
server's environment if your launcher already builds the tunnel.

### Credentials on first run

Ziya defaults to AWS Bedrock but works with several providers. On first run it
detects which credentials you already have and, if AWS isn't set up but exactly
one other provider is, **auto-selects that provider and tells you it did so**
(once). Set the environment variable for whichever provider you want:

```bash
export ANTHROPIC_API_KEY=sk-ant-...   # or: ziya --endpoint anthropic
export OPENAI_API_KEY=sk-...          # or: ziya --endpoint openai
export GOOGLE_API_KEY=...             # or: ziya --endpoint google
aws configure                         # AWS Bedrock (the default)
ziya --profile my-profile             # use an existing named AWS profile
```

**No cloud account at all?** Run a model locally with Ollama, LM Studio or
llama.cpp and point Ziya at it:

```bash
ollama pull qwen2.5-coder:7b        # or: ./ds4-server --ctx 100000 (DwarfStar)
ziya --endpoint local
```

That is the whole setup. With nothing else configured Ziya scans the
well-known loopback ports — Ollama `:11434`, DwarfStar and oMLX `:8000`, LM
Studio `:1234`, llama-server `:8080` (plus whatever port an installed oMLX
has saved in its settings) — and **every server that answers becomes its
own endpoint** in the model picker: *Local · DwarfStar (:8000)*, *Local ·
oMLX (:8000)*, *Local · Ollama (:11434)*, each listing exactly the chat
models that server reports (oMLX's embedding, reranker and document-converter
entries are left out). Pick
a model and you have picked its server; nothing guesses. `--endpoint local`
is shorthand for "the local server" — with one running it is that one, with
several it takes the first and names the others in the log (pass one as
`--endpoint local-dwarfstar`, or switch in the picker). Ziya then asks the
server what each model supports and budgets against its **full context
window** — DwarfStar reports the `--ctx` it was launched with; on Ollama the
length is also sent as `num_ctx` on every request, so you are not stuck at
Ollama's 4k default. Small Ollama models sometimes write a tool call as
plain JSON text instead of a real call (qwen2.5-coder:7b does); for
Ollama-served models Ziya recognises a response that *is* such an object
and runs the tool rather than printing the JSON.

Override only when the defaults are wrong for you: `ZIYA_LOCAL_MODEL_URL`
to *add* a server the scan cannot see (another port, or a LAN inference
box), `ZIYA_LOCAL_MODEL` to choose among several models on one server,
`ZIYA_LOCAL_TOKEN_LIMIT` to cap the window if its KV cache does not fit in
memory.

If **no** provider is configured, Ziya prints this full list so you know your
options. If **more than one** non-Bedrock provider is configured, it won't guess
— pick one with `--endpoint`.

---

## Basic Usage

### Selecting context

The left panel opens on the **Chats** tab the first time you use Ziya. Switch to the **Files** tab to see your project's file tree. Check the files you want the model to see. The token count in the toolbar shows how much context you're using — uncheck files you don't need to stay within the model's limits. The panel reopens on whichever tab you used last.

### Chatting

Type your question in the input at the bottom and press Enter. The model responds with explanations, code suggestions, or diffs.

Inline HTML mockups and figures grow to fit their content up to `80vh`, then scroll internally. Use the pop-out preview for a larger view.

### Moving and resizing

Press Escape to cancel a drag. Switching away from the window or losing the held mouse button also cancels it. Drop a conversation or folder on a valid row or the root drop zone to move it; releasing elsewhere leaves it in place. Width changes already shown by simple resizers remain, but cancellation does not commit a drop, table sort/reorder or task-pane snap.

### Waiting for commands

Managed-job waits observe a running command. Cancelling a wait does not stop the command; use `job_kill` to terminate it. Waits use a separate bounded worker pool so they do not occupy the default workers used by interactive requests.

### Applying code changes

When the model suggests a change as a diff block, an **Apply** button appears inline. Click it to write the change directly to your file. An **Undo** button appears after application if you want to revert.

### Switching models

Click the model name in the top toolbar to switch. The model picker shows all models available to you.

### Skills

Skills give the model standing instructions for a conversation — a review style, a communication style, a focus area. Activate one or several from the Skills panel. You can also create your own from any repeatable instruction you find useful.

### Conversation lineage icons

The sidebar's lineage icon describes how that row was created:

- **Sprout:** a child started directly by the model, with either copied history or a summary.
- **Fork:** a fork, including a fork of a child or a continuation.
- **🧬 DNA:** a handoff continuation, including a continuation of a fork of a child.

An ordinary new conversation uses the chat bubble. Indentation shows ancestry;
handoff brackets and segment numbers group continuations without hiding DNA.

---

## Startup Options

All of these can also be set in the browser UI after startup.

```bash
ziya                              # Use current directory as project root
ziya --root /path/to/project      # Specify project root
ziya --model sonnet4.0            # Start with a specific model
ziya --model opus4.6 --root ~/myproject
ziya --profile my-aws-profile     # Use a specific AWS credentials profile
ziya --region us-east-1           # Use a specific AWS region
ziya --port 8080                  # Run on a different port (default: 6969)
ziya --endpoint google            # Use Google Gemini instead of Bedrock
ziya --list-models                # Print all available models and exit
```

---

## Terminal (CLI) Mode

Ziya also works without a browser:

```bash
ziya chat                              # Interactive terminal chat
ziya ask "explain the auth flow"       # One-shot question, prints answer and exits
ziya review --staged                   # Review staged git changes
ziya explain utils.py                  # Explain a file
git diff | ziya review                 # Pipe a diff for review
cat error.log | ziya ask "what's wrong?"
ziya shadow ssh prod-42                # Wrap a terminal so chat sessions can read it
```

CLI mode uses the same model and credentials as the server. See `Capabilities.md` for the full CLI reference.

**Shadow sessions.** `ziya shadow` runs your shell (or any command) inside a
transparent wrapper that journals the session locally. Nothing is installed on
the remote side — it observes your own terminal from the local end. In any
other Ziya chat you can then ask "why did that deploy fail?" and the model
reads the actual terminal bytes via `shadow_list` / `shadow_read`. Press
`C-x C-z` inside the shadowed terminal for a one-line menu (ask a question,
relabel the session, instrument the shell for exact command boundaries).
Phase 1 is read-only: the chat can look and leave notes, never type.
Password-style input is masked before it reaches disk; the journal lives at
`~/.ziya/shadow/sessions/` (mode 0600) and is deleted when the session ends.

You can always tell a shadowed terminal apart: its background is tinted for
the life of the session (deeper, with an amber cursor, while a chat holds
control), the window title carries a `⏺` prefix, and the tint survives
`clear` and ssh hops because it is your local terminal's setting (iTerm2 and
ghostty both support it). Tune or disable it with `ZIYA_SHADOW_TINT=#rrggbb`
/ `ZIYA_SHADOW_TINT_CONTROL=#rrggbb` / `ZIYA_SHADOW_TINT=off`. For a marker
in the prompt itself, the shadowed shell has `ZIYA_SHADOW_SESSION` set, so in
`.zshrc`:

```zsh
[[ -n $ZIYA_SHADOW_SESSION ]] && PROMPT="%F{yellow}⏺%f $PROMPT"
```

Ziya finds command boundaries by watching for the prompt to come back, which
needs nothing installed on any host. A command a chat runs with
`shadow_send` also gets its real exit code: the line is typed with a short
POSIX suffix (`; _zx=$?; printf …; (exit $_zx)`) that the host's own shell
runs to report the status. You will see that suffix in the terminal and in
the remote shell's history. Commands you type yourself show
`→ done (exit code unknown)`. `C-x C-z` → `i` types OSC 133 hooks into
the shell you are in, for that shell's lifetime only, which gives exact
boundaries and exit codes until it exits. Moving between hooked and
un-hooked shells (ssh in and out) is handled: an un-hooked stretch falls
back to prompt detection until the marks return. Optionally, if you also
want exact codes for commands you type on a host you control,
`ziya shadow --hooks zsh` (or `bash`, 4.4+) prints the same hooks as a
block for that host's rc file. Nothing requires it.

To let a chat run commands in a session you already have open, press
`C-x C-z` then `c` to raise the control ceiling (`supervised` = you approve
every command; `gated` = only commands outside the read-only policy ask;
`unrestricted` = no prompts), then ask the chat to take control and press
`g` at the banner. `C-x C-z` then `r` revokes.

A chat holding control can also send control keys (`shadow_send_keys`):
`ctrl-c` to stop a command that will not end, `q` to leave a pager. Those
two are sent without asking. Any other key (Enter, arrows, `ctrl-d`, …) can
submit or recall text the command policy never saw, so under `gated` it asks
at your terminal first and under `strict` it is refused. Your terminal shows
`chat <id> sent ctrl-c` when it happens.

---

## Troubleshooting

**A project, file-tree or handoff load times out** — The request is aborted and an error appears instead of leaving the interface disabled. Retry the project switch, refresh the file tree, or reopen the handoff drawer. Deadlines cover stalled response bodies as well as requests.

**The chat token estimate drops to zero** — A failed estimate or invalid reply falls back to zero and logs a warning; a later successful estimate replaces it. Zero in this case is not proof that the conversation uses no tokens.

**A closed modal still blocks clicks briefly** — If its close animation cannot finish, a one-second watchdog completes the modal's normal cleanup. This requires the JavaScript event loop to remain responsive.

**"AWS credentials have expired"** — Run `aws sso login` to refresh, then restart Ziya.

**"Input is too long"** — Deselect files from the context panel. Fewer files = more room for the conversation.

**Diff failed to apply** — The most common cause is that the file changed between when the model read it and when you clicked Apply. Try asking the model to re-examine the file and regenerate the diff.

**A LaTeX diagram fails with `Undefined control sequence \CF_...`** — a chemfig package bug, not an error in the diagram: chemfig 1.81 (2026/09/01) removed an internal macro that its own `\lewis` module still uses. Ziya supplies the missing definition automatically, so you should not see this; if you do, the error message names the macro — report it with the output of `kpsewhich chemfig.tex` and the `\CFver` line from that file.

**A pgfplots surface is flat-shaded, with a warning about `shader=faceted`** — Smooth (`interp`) shading needs the PNG path, which needs `pdflatex` and Ghostscript. Install both and the same diagram renders with smooth shading.

---

## Personal Model Filtering

If you're on a personal AWS account and only have certain models enabled, you can restrict the model picker to just those. Create `~/.ziya/models.json`:

```json
{
  "allowed_models": ["sonnet4.0", "haiku-4.5"]
}
```

Models not in the list simply won't appear. The model definitions themselves (capabilities, token limits, etc.) are unchanged — this is just a filter.

---

## MCP Tools

Ziya can connect to external MCP (Model Context Protocol) servers to give the model additional capabilities — shell access, web search, internal databases, and more. See your server's documentation for setup instructions.
