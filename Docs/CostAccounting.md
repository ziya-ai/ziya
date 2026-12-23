# Cost Accounting

Ziya records every model call it makes — chat, Task Card runs, delegates,
the CLI — in a local ledger and prices it against a catalog of list prices,
a user override file, or a plugin-supplied rate plan. Design rationale:
[design/CostModel.md](../design/CostModel.md).

## What is recorded

One row per provider call in `~/.ziya/usage.db` (SQLite; `ZIYA_HOME`
honoured). Each row carries:

| Field | Meaning |
|---|---|
| `provider`, `model_id`, `region` | The billing endpoint (`bedrock`, `anthropic`, `openai`, `google`, `zai`, …), the **resolved** model id (never the alias), and region. The same weights cost different amounts on different endpoints. |
| `tier` | Service tier the call was **billed** at: `standard`, or `flex`/`priority`. The `estimate` row records the tier a Task Card run *requested*; when the provider reports usage the row is updated to the tier the service echoed back (Bedrock `x-amzn-bedrock-service-tier` / `serviceTier`), or to `standard` when the model rejected the requested tier and the call was retried without one. A `flex` row therefore means Flex was actually applied, not merely asked for. Rows recorded before this rule existed can be relabelled with `scripts/usage_ledger_relabel_tier.py` (dry-run by default). |
| `status` | `estimate` — Ziya's pre-flight count, written when the request is dispatched. `actual` — replaced in place when the provider's usage block arrives. A call that never returns usage (throttle, abort) stays `estimate`. |
| `dims` | Token counts per dimension: `input`, `output`, `cache_read`, `cache_write_5m`, plus `reasoning` where reported. |
| attribution | `user`, `project_id`, `conversation_id`, `run_id` / `block_id` (Task Cards), `source` (`chat`, `task`, `delegate`, `cli`). |

**Tokens are the durable fact; cost is derived.** Rows are never re-priced
in place. Cost is computed when you ask for it, against the catalog entry
that was in force at the row's timestamp, and every figure is tagged with
the catalog version and plan that produced it.

## How a figure is displayed

| Rendering | Means |
|---|---|
| *italic* | at least one row in the total is an `estimate` |
| **bold** | every row is provider-reported (`actual`) |
| *partial* / `unpriced_dims` | some tokens had no rate; the figure is a floor, not a guess |
| `null` / unknown | no rate at all for this model — **never shown as $0** |

Zero is a real price (local models via Ollama) and is displayed as `$0.00`.

Provenance of the **rate** is independent of the estimate/actual status of
the **tokens**:

| Provenance | Rate came from |
|---|---|
| `list` | the built-in public catalog |
| `custom` | your `pricing.json` entry, an override plan, or a discount-table hit |
| `default_rule` | a discount plan's fallback rule (e.g. "new Claude models → 50%") |
| `unknown` | nothing matched |

## `~/.ziya/pricing.json`

Your own prices. Entries here win over the built-in catalog when both
match, so this is where internal transfer prices, negotiated rates, and
prices for models newer than the shipped table go. The file is re-read
when its modification time changes — no restart.

```json
{
  "revision": "internal-2026-09",
  "entries": [
    {
      "provider": "bedrock",
      "model_pattern": "*anthropic.claude-opus-4-7*",
      "region": null,
      "effective_from": "2026-06-01",
      "unit_prices": {
        "input": 5.0, "output": 25.0,
        "cache_read": 0.5, "cache_write_5m": 6.25, "cache_write_1h": 10.0
      },
      "tier_factors": {"standard": 1.0, "flex": 0.5, "batch": 0.5},
      "long_context": {
        "above_input_tokens": 200000,
        "unit_prices": {"input": 10.0, "output": 37.5}
      }
    }
  ],
  "plan": {"type": "public"}
}
```

- `unit_prices` are **USD per million tokens**. Omit a dimension (or set it
  to `null`) to leave it unpriced rather than guess.
- `model_pattern` is a shell glob against the resolved model id. Bedrock ids
  carry `us.` / `eu.` / `global.` prefixes and `-v1:0` suffixes; `*…*`
  absorbs both.
- Entries are **dated**. To change a price, add a new entry with a later
  `effective_from` rather than editing the old one, so history still prices
  at what it cost then.
- `tier_factors` must list every tier you use; a row whose tier has no
  factor is unknown, not standard.

### `plan` — how list prices become your prices

| `type` | Behaviour |
|---|---|
| `public` | list price × 1.0 (default) |
| `zero` | everything costs 0; optional `"providers": ["local"]` scopes it (the built-in catalog already prices the `local` endpoint at zero) |
| `override` | `"rates": [{provider, model_pattern, unit_prices, tier_factors?}]` — absolute rates; unmatched models fall through to list |
| `discount_table` | `"discounts": {"provider/model-glob": 0.40}`, ordered `"default_rules": [{"pattern": "anthropic/claude-*", "discount": 0.5}]`, `"unlisted_discount": 0.7` — `list × (1 − d)`; cache and batch inherit the model's discount |

A closed-source plugin can supply the plan instead by registering a
`RatePlanProvider` (`app/plugins/interfaces.py`); a plugin plan takes
precedence over the file's `plan`, which takes precedence over `public`.
This is the seam for organisational transfer-pricing tables that should not
be published.

## Built-in catalog

`app/config/pricing.py::BUILTIN_CATALOG`, revision `CATALOG_REVISION`.
This table ships with the package and is the **only** price source a normal
install has — `pricing.json` is an override for internal or negotiated
rates, not a prerequisite. It carries public on-demand list prices for the
Claude 3.x–5.5 family including Fable 5 / 5.1 / 5.2 and Mythos 5 / 5.1 / 5.2 (Anthropic
and Bedrock, same list), Amazon Nova, DeepSeek R1, gpt-oss, Llama 3.3/4 and
Qwen3-Coder on Bedrock, GPT‑4o/4.1/5 and o‑series on OpenAI, the whole
Gemini direct line (2.5 Pro/Flash/Flash‑Lite, 3 Flash and 3.1 Pro preview,
3.1 and 3.5 Flash‑Lite, 3.5–3.8 Flash, plus the shut-down 2.0 and 3 Pro
rows so history still prices), GLM‑4.5/4.6, and Ollama at zero. Claude 4.6
and later bill the full 1M context at the standard rate; only Sonnet 4.5 and
earlier, and the Gemini Pro cards, carry the >200k step-up.

Gemini notes (ai.google.dev/gemini-api/docs/pricing, read 2026‑10‑01):
Batch and Flex are 0.5× and Priority 1.8× of standard on every 2.5/3.x text
model; 3.6/3.7/3.8 Flash are at an introductory $0.75 / $3.75 / $0.075
through 2026‑12‑31 and double on 2027‑01‑01 (two dated rows, so a December
call and a January call price differently without a catalog change); the
audio-input surcharge on the Flash‑Lite / 3 Flash cards is not modelled;
Google does not halve the 3.1 Pro Batch cache-read rate, which a uniform
tier factor cannot express, so that one cell prices slightly low. **Gemini
4** (read 2026‑12‑21) is flat, with no long-context step-up, and has the
same tier factors: Carbon $4 / $20 / $0.20, Neon $3 / $15 / $0.15, Hydrogen
and Helium $1.50 / $7.50 / $0.075. **Rerouted models** are priced at the
model Google bills them as, from the day it began: Argon at its
introductory $2 / $10 from 2026‑09‑30 and at Carbon rates from 2026‑12‑15;
2.5 Pro at its own card until 2026‑11‑30 and at 3.8 Flash rates from
2026‑12‑01. 2.5 Flash is routed to 3.5 Flash‑Lite, whose card equals its
own. 3.5 Flash keeps its card: Google gives no date for its reroute to
3.6 Flash.
`gemini-pro-latest` (the `gemini-latest` alias) is a floating pointer and
is intentionally unpriced; use the concrete model if cost matters.

OpenAI direct (platform.openai.com/docs/pricing, read 2026‑10‑01): the
GPT‑6 line (Astra / 6.1 Sol / Sol / Luna), GPT‑5.6 Sol / Terra / Luna and
GPT‑5.4 / 5.5 (incl. Pro and Mini) are priced. Prompts over 272K input
tokens bill the whole request at 2× input and cache rates and 1.5× output;
Batch and Flex are 0.5× and Fast mode (the renamed Priority tier) 2×. The
GPT‑6 cards also bill cache *writes* at 1.25× input (`cache_write_5m`). The
Pro cards publish no cached-input rate, so a cached Pro call shows as
partial. `gpt-5.6-sol` is promotional pricing through at least 2026‑11‑21.
z.ai GLM‑4.7 through 5.3 (incl. Flash / FlashX) and Meta Muse Spark 1.1–1.3
(Standard $1.25 / $4.25 / cached $0.15; Contributor $0.10 / $0.20 / $0.002)
are priced from the vendors' pages read the same day.

Amazon Ergo 1.0 on Bedrock (model card, read 2026-12-01) is priced from its
launch day by profile: Global $1.00 / $3.00, cache read $0.03, cache write
$1.25; US Geo 1.1x those. Ergo caches prompts on its own, so most of a
request's prompt is billed as a cache write or a cache read, not as input.
Flex and Batch bill at the standard rate; a Priority row is unknown.

**Deliberately unpriced** (no confident public figure at the time the table
was written — add them to `pricing.json`): GPT‑5.6 / GPT‑6 *on Bedrock*
(AWS bills these itself and its pricing page is not machine-readable);
DeepSeek v3.x; Kimi K2.x / K3; MiniMax M2.x; Qwen3‑Next; Nova 2; Grok;
Mistral / Devstral; Nemotron; Gemma. Nova cache-read rates are also omitted, so Nova totals show
as partial when caching is in play. Bedrock `flex` factors are listed only
where the provider publishes one (OpenAI); a Bedrock row billed at Flex for
a model with no factor is unknown, not standard.

Rate cards change; treat the built-in table as a starting point and the
catalog version stamped on every figure as the thing that tells you which
table produced it. To refresh it: add a dated entry (`effective_from`)
rather than editing an old one, cite the provider's pricing page in the
entry `note` or the commit, bump `CATALOG_REVISION`, and extend
`tests/backend/test_cost_model.py::test_builtin_catalog_prices_current_claude_bedrock_ids`
with the resolved id you expect to price.

## Where to see it

Cost is deliberately kept out of prominent view: there is no cost figure in
the chat stream, the sidebar or the Manage Projects dialog. Tokens are
recorded regardless of what is displayed, so every view below prices the
whole ledger, including calls made before a view was first opened. There
is no per-scope show/hide setting.

Where cost appears:

- **Usage & cost…** (a link at the bottom of the model configuration modal,
  under the model facts): the global view. Group by
  month, day, project, model, source, tier or conversation over the last
  7 / 30 days, this month, or all time; scope to the current project or
  every project. Bold/italic and `unpriced` follow the rules above; `*`
  marks a figure with unpriced dimensions, and hovering a cost shows list
  vs. effective price, provenance and what is missing. A banner reports the
  share of records with no rate and points at `pricing.json`.
- **Conversation menu → Info**: a `Cost` line with the conversation's total
  and its token counts, from the same ledger, broken down into the chat's
  own turns and each Task Card run launched from the conversation ("Release
  sweep run #3 · done · 2h 14m · $8.04"). A conversation whose only spend
  is a run therefore shows that run, not "no usage recorded". Clicking a
  run opens its Resources panel inline. Under the total, one line per
  model that answered a call (chat turns and runs together), so a
  conversation that changed models shows each model's share.
  Conversations it started with `chat_spawn` (reporting spawns, deep and
  exhaustive research children, at any depth) are rolled in: their turns
  are metered under the child's own id, so the headline is this
  conversation plus every spawned descendant ("· incl. 3 child
  conversations"), the per-model lines cover the same rows, and each child
  gets a row at its own cost, indented by depth, so the rows add up to the
  headline. Forks and handoffs are not children: the user started them,
  and they report their own cost. `GET /api/usage/conversation/<id>`
  keeps `totals` for this conversation alone and adds `children` (each
  with `cost` and `subtree`) and `rollup` (`totals`, `models`,
  `conversations`); children are found only when `project_id` is passed.
- **Task run tile → Resources**: a collapsible line under every run (live,
  done or historical) that expands to wall clock, model time (sum of
  provider call durations), turns, tool calls, tokens by dimension, cost
  with list price and Flex/standard mix, tool-side CPU, the files the run
  wrote and the disk its record and `.ziya/task-runs/<run>` scratchpad
  occupy — then the same per block. Unlike the metrics strip inside the
  result, it does not collapse with the result and exists for runs that
  produced none.

  Two figures are measured on the server at write time and carry caveats:
  *tool CPU* is the user+system time of the shell commands (and what they
  ran) that finished during each task, not the model's CPU, and under a
  Parallel fan-out concurrent tasks share one process so the figure
  over-counts (the panel says so). *Files written* are the paths the model
  named to the write tool; a shell redirection or a script that writes is
  not seen.

Task-run ledger rows carry the id of the conversation the run was launched
from (`source=task`, plus `run_id` and `block_id`). Rows written before this
was recorded name only the run; the Info tab still finds those runs through
the conversation's task bindings.

Both the Info tab line and the Resources panel are always present; neither
can be hidden, and neither is shown anywhere more prominent than its own
dialog.

## API

| Endpoint | Returns |
|---|---|
| `GET /api/usage/summary` | catalog version, active plan, ledger path and row count |
| `GET /api/usage/rollup?by=model` | grouped totals — `by` ∈ `user`, `project`, `conversation`, `run`, `block`, `model`, `provider`, `tier`, `source`, `day`, `month`, `status` |
| `GET /api/usage/records?conversation_id=…` | raw rows, each with its computed cost line |
| `GET /api/usage/conversation/{id}?project_id=…` | one conversation's cost split into its own turns and each Task Card run launched from it; `project_id` lets bound runs be found |
| `GET /api/v1/projects/{p}/task-runs/{run}/resources` | one run's resource report: wall, model time, turns, tool calls, tokens, cost, CPU, files written, disk, per block |
| `GET /api/usage/catalog` | the effective catalog entries |

Rollup and records accept `since` / `until` (unix seconds or ISO date),
`project_id`, `conversation_id`, `run_id`, `provider`, `source`.

## Not (yet) covered

- Background memory extraction does not go through the metered executor and
  is not yet in the ledger.
- Per-turn cost in the live chat stream (a new SSE event) is pending.
- Reconciling to a provider invoice to the cent is a non-goal: rates revise
  retroactively and credits post later. Figures are labelled with the
  catalog version they used.
