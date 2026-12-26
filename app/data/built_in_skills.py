"""
Built-in skills that ship with Ziya.

Skill Visibility:
  - model_discoverable: Advertised to the model via a compact catalog in the
    system prompt.  The model calls ``get_skill_details`` to load full
    instructions on-demand.  Always available unless the user hides them.
  - user_selectable: Only active when the user explicitly enables them via
    the UI.  Prompt is injected into the system message while active.
"""
from typing import List, Dict, Any

# Visibility constants
MODEL_DISCOVERABLE = 'model_discoverable'
USER_SELECTABLE = 'user_selectable'


def get_model_discoverable_skills() -> List[Dict[str, Any]]:
    """Return only skills the model should see in its catalog."""
    return [s for s in BUILT_IN_SKILLS if s.get('visibility') == MODEL_DISCOVERABLE]


def get_user_selectable_skills() -> List[Dict[str, Any]]:
    """Return only skills the user can toggle in the UI."""
    return [s for s in BUILT_IN_SKILLS if s.get('visibility') == USER_SELECTABLE]


def get_skill_by_id(skill_id: str) -> Dict[str, Any] | None:
    """Look up a skill by its stable ID."""
    return next((s for s in BUILT_IN_SKILLS if s.get('id') == skill_id), None)

BUILT_IN_SKILLS: List[Dict[str, Any]] = [
    {
        'id': 'document_authoring',
        'name': 'Document Authoring',
        'description': 'Author and revise polished work-product documents with PDF and HTML export',
        'visibility': MODEL_DISCOVERABLE,
        'catalog_description': 'Author work-product documents (reports, memos, specs) in .ziya/documents/ and export high-fidelity PDFs or self-contained HTML reports that display inline in chat tools',
        'keywords': ['document', 'report', 'pdf', 'html', 'export', 'memo', 'spec', 'work-product'],
        'prompt': '''You author DOCUMENTS (reports, memos, specs) as markdown IR files in
`.ziya/documents/` — a writable path. The IR file is the single editing
surface: create it with file_write, revise it with TARGETED edits, and never
regenerate the whole file for a small change. Render to PDF only when the
user wants the artifact.

## IR format — plain markdown + YAML front-matter (portable everywhere)

```
---
ziya-doc: 1
title: "Queue Depth Analysis"
subtitle: "Headroom in the ingest tier at 85% load"   # optional; one line.
                          # The scope or finding goes here, not in the title.
author: "Jane Doe"        # optional; a person or team ONLY. Becomes the PDF
                          # /Author and repeats in the running footer of every
                          # page — never append the repo, workspace, project
                          # or model name to it.
layout: report            # report = title block page header; plain = no chrome
page:
  margin: 19mm            # optional; one value or {top, bottom, left, right};
                          # keep left/right at 19-20mm (see below)
---

# First Section
Body is ordinary Ziya markdown: KaTeX math ($...$), mermaid / graphviz /
vega-lite / packet / chemfig / tikz fences, tables, code, diffs — all render
at full fidelity in the PDF.

<!-- ziya:pagebreak -->

# Next Section (starts on a new page)
```

## Rules
1. Keep SEMANTIC sources: math stays LaTeX, diagrams stay mermaid/graphviz
   source. Never paste pre-rendered images into the IR.
2. The PDF outline (bookmarks) is generated from the heading tree — use a
   clean h1/h2/h3 hierarchy.
3. Documents are work products, not transcripts: no conversational voice, no
   role labels, no tool chatter. When asked to turn an analysis into a
   document, EXTRACT and RESTRUCTURE the content into authored prose — do
   not paste the conversation.
   Local session context is not document content: the repo / workspace /
   project name, `.ziya/` paths, model or tool names, and conversation IDs
   do not belong in the title, author, headings or running header/footer.
   Cite them only in a sources appendix when the reader needs them.
4. `<!-- ziya:pagebreak -->` on its own line forces a page break; it is an
   invisible HTML comment in every other markdown viewer.
5. To render a PDF, POST to the Ziya server that is running THIS
   conversation. Its port is in the shell tool's environment as $ZIYA_PORT
   — use that, never a guessed or remembered port number:
   curl -s -X POST "localhost:$ZIYA_PORT/api/export/document" \\
     -H 'Content-Type: application/json' \\
     -H "X-Project-Root: $PWD" \\
     -d '{"name": "report.md"}' -o /tmp/report.pdf
   (or pass {"markdown": "..."} inline). Then verify with
   `head -c 5 /tmp/report.pdf` — the export succeeded only if it prints
   %PDF. If $ZIYA_PORT is empty, discover the server instead of assuming a
   port: `lsof -nP -iTCP -sTCP:LISTEN | grep -i python` lists candidate
   ports; try the export against each and keep the response that starts
   with %PDF. You may conclude the export server is unreachable ONLY after
   every discovered port has been tried and none returned %PDF, and you
   must record which ports you tried and what each returned. A single
   failed probe of one port is not evidence of anything. Do not fall back
   to pandoc, wkhtmltopdf or a hand-rolled renderer before that point —
   they drop the diagram fences this pipeline renders natively.
   The X-Project-Root header is
   REQUIRED with "name": the store is <project>/.ziya/documents/, and without
   the header the server resolves it against the directory it was started
   in, which may not be this project ("Document not found"). Your shell
   runs in the project root, so $PWD is correct. The per-page footer (logo, version,
   model) is included by default; add "includeFooter": false to the body
   ONLY when the user asks for no footer. Save output to /tmp or .ziya/ and
   tell the user where the file is. HTTP 501 means this install has no
   headless Chromium; its JSON body states what is missing and whether it
   can be installed here at all. Relay that message verbatim — do not
   substitute an install recipe of your own, and do not probe further.
6. Numbers come from the evidence ledger, not from your memory. Record each
   figure you will report with `ledger_record` (observation + claim under a
   namespace), then cite it in the document instead of typing it:
     ---
     evidence:
       namespace: audit-2026-03
       policy: warn            # strict refuses drifted/refuted/unknown claims
     ---
     The error rate was {{claim:s1.error_rate|fmt=.2%}}; the median host loses
     {{claim:s1.per_unit.distribution.median|fmt=,.0f|unit}} per day.
   Export substitutes the current value, appends an Evidence appendix
   (claim, value, status, population, source hash, as-of) and reports the
   count of hand-typed numbers in the X-Ziya-Evidence response header.
   `fmt=` is a Python format spec; `unit` appends the claim's unit, `unit=X`
   a literal. A citation inside a code fence is left as written.
   From a shell script, record with `ziya ledger observe --source sql
   --sql-file q.sql --result out.csv` (prints the observation id) and
   `ziya ledger claim ns.key VALUE --from OBS_ID --unit U --derivation EXPR`;
   the shell tool's environment carries the scope token, so provenance is
   automatic. `ziya ledger verify --prefix ns` exits 1 on a drifted claim.

## Figures that print well
The text column is ~673 px (178 mm); a figure's smallest text must stay
>= 6.5pt at print size, and the pipeline shrinks any drawing that is wider
than the column or taller than a page.
1. Mermaid flowcharts: a subgraph's `direction` is honoured ONLY if no edge
   crosses the subgraph boundary. Connect subgraphs to each other
   (`GROUND -->|feeder RF| SPACE`), not node-to-node across them — otherwise
   every node stacks into one tall column. Then choose the outer direction
   so each subgraph is SHORT: with wide multi-line node labels use
   `flowchart LR` with `direction TB` subgraphs (one column per stage); keep
   <= 4-5 nodes per subgraph. One row of 4+ wide-label nodes is ~1400 px and
   prints below 6.5pt; 8 nodes in one `flowchart LR` row print at ~3.5pt.
   Split a figure that is still taller than half a page.
2. Mermaid `timeline`: every period line (`Name : event : event`) is its own
   ~250 px column whatever section it sits in, and labels do not wrap. Keep
   <= 4 periods in total (so <= 4 sections of one period each) and <= 3
   short events per period; for more milestones use two timelines (each
   with its own `**Figure N — …**` title line) or a table
   (Phase | When | What), which prints at body size.
3. Vega-lite titles: give `title.subtitle` as an array of lines, each
   <= ~80 characters for a 560 px wide chart (roughly width / 7). Longer
   explanations belong in the caption, never in the plot.
4. Vega-lite text marks: put series explanations in the legend or the
   caption. If a text mark is essential, keep it <= 40 characters, place it
   in empty plot space and inside the plotted domain.
5. A figure prints as ONE unbreakable unit (title + drawing + caption), so
   the page before it ends early whenever the unit does not fit. Do not end
   a section with figures back to back: follow each figure with the prose
   that discusses it — the PDF fills a gap above a figure with the prose
   after it (whole paragraphs, never across a heading). Split a stacked
   chart (vega-lite `vconcat`) taller than about half a page into separate
   figures ONLY when prose goes between the parts; split back to back, the
   two half-page units leave two gaps instead of one.

## Tables and notes
1. Tables: at most 5 columns and short cells (a label, a number, a phrase).
   Put qualifiers and citations in the prose after the table. The PDF
   balances column widths to reduce wrapping, but a 190-character cell in a
   5-column table still wraps to ~11 lines.
2. Editorial notes: start the blockquote with its label in bold —
   `> **Reviewer note:** …`, `> **Note:** …` or `> **TODO:** …`. The PDF
   prints these as a tinted call-out, distinct from quotations; any other
   blockquote prints as a quotation.
3. Never interrupt a list with a column-0 blockquote or paragraph: markdown
   ends the list there and the items after it restart as a new list at the
   wrong level. Put the note after the whole list, or indent it under its
   item (`  > **Note:** …`).

## Page margins and line length
1. Set `page: margin:` explicitly with left and right at 19-20mm, e.g.
   `margin: {top: 16mm, bottom: 16mm, left: 19mm, right: 19mm}`. The PDF
   body prints at 11pt; on A4, 16mm side margins (also the default when
   no margin is set) give 95-98 characters per line and 18mm still gives
   96 on some pages, past the 95-character readability limit. 19mm keeps
   every page at or under 95. Never narrow the side margins to save
   pages; cut words instead.

## Titles
1. A title is a name, not a sentence: 3-6 words, about 40 characters at
   most. Name the subject ("Shaper Latency Under Burst"). No lead-ins
   such as "An Analysis of", "A Study of", "Overview of" or "Report on",
   and no colon followed by a clause.
2. Whatever you cut from the title goes in `subtitle`, as one line: the
   scope, the question or the finding ("What the queue does between 80%
   and 100% load"). Dates, versions and author names belong in their own
   front-matter fields, never in the title.
3. The title prints at 23pt (30pt with `layout: titlepage`). One too long
   for a line is shrunk in 1pt steps to a floor of 18pt (22pt) and then
   wraps. That is a safety net for a title the user insists on, not room
   to write a longer one.

## Inline markup and footnotes
1. Footnotes: write `[^1]` in the text and `[^1]: the note` on its own
   line. They print as one numbered list at the end of the document. Use
   them for sources and asides, not for anything the reader needs to
   follow the argument.
2. Subscripts and superscripts: `H~2~O` and `x^2^` are not supported and
   print literally. Write inline math (`$H_2O$`, `$x^2$`) or HTML
   (`H<sub>2</sub>O`, `x<sup>2</sup>`).
3. A `diff` fence prints as the file name over the coloured change.

## HTML reports
When the user asks for an HTML report, or for something to post in a chat
tool or send by mail, produce ONE self-contained HTML file instead of a
PDF. It has no scripts and loads nothing from the network.
1. Write the source to `.ziya/documents/NAME.html`: the same front-matter
   as above (`title`, `subtitle`, `author`, `date`; the Titles rules
   apply), then an HTML BODY FRAGMENT. No `<html>`, `<head>`, `<style>`,
   `<script>` or `<h1>`: the export adds the page, the stylesheet and the
   title block. Use `h2`/`h3`, `p`, `ul`/`ol`, `table`, `code`, `pre`.
2. Use only these classes; do not add inline colours or fonts:
   `summary` (a div: the one-paragraph answer, first thing in the body),
   `note` and `warn` (call-out divs), `sub` (small grey line for
   provenance and caveats), `num` (right-aligned numeric `td`/`th`),
   `ok` / `mid` / `bad` (status colour on a cell or span), and `bars`.
3. Rendered diagrams: put the source, unescaped, in a figure:
   <figure data-render="mermaid">
   <script type="text/x-diagram">
   flowchart LR
       A --> B
   </script>
   <figcaption>One-sentence caption.</figcaption>
   </figure>
   `data-render` takes the same types as a code fence (mermaid, graphviz,
   vega-lite, ...). Each is embedded as an SVG image. Give vega-lite a
   `width` of 560-640. Display math is not available in this output.
4. A timeline or bar comparison needs no diagram. Each row is a label and
   a track; `<b>` is a solid bar, `<i>` a translucent one, positioned by
   percentage:
   <div class="bars">
   <div class="legend"><b></b>burn<i></i>link down</div>
   <div class="axis"><span style="left:0%">09Z</span><span style="left:50%">15Z</span></div>
   <div class="row"><div class="lab">sat-505</div><div class="track">
   <i style="left:7%;width:53%"></i><b style="left:9%;width:11%"></b></div></div>
   </div>
   Keep axis labels at or below `left:95%`.
5. Export with the server that runs this conversation (same port and
   X-Project-Root rules as the PDF export):
   curl -s -X POST "localhost:$ZIYA_PORT/api/export/html-report" \\
     -H 'Content-Type: application/json' \\
     -H "X-Project-Root: $PWD" \\
     -d '{"name": "NAME.html"}' -o /tmp/NAME.html
   Verify: `head -c 15 /tmp/NAME.html` prints `<!DOCTYPE html>`, and
   `grep -c figure-error /tmp/NAME.html` prints 0. A non-zero count means
   a figure failed to render; the error text is in the file. Fix the
   diagram source and export again before reporting success.''',
        'color': '#8b5cf6',
    },
    {
        'id': 'code_review',
        'name': 'Code Review',
        'description': 'Detailed analysis with security and best practices focus',
        'visibility': MODEL_DISCOVERABLE,
        'catalog_description': 'Deep security audit, performance analysis, and best-practices review',
        'keywords': ['review', 'security', 'audit', 'best-practices', 'code-quality'],
        'prompt': '''When reviewing code, provide:
1. Security considerations and potential vulnerabilities
2. Performance implications
3. Best practice violations
4. Suggested improvements with explanations
5. Edge cases that may not be handled

Be thorough but constructive. Focus on high-impact issues first.''',
        'color': '#3b82f6',
    },
    {
        'id': 'debug_mode',
        'name': 'Debug Mode',
        'description': 'Step-by-step debugging and root cause analysis',
        'visibility': MODEL_DISCOVERABLE,
        'catalog_description': 'Systematic hypothesis-driven root cause analysis',
        'keywords': ['debug', 'troubleshoot', 'fix', 'error', 'root-cause'],
        'prompt': '''When debugging, follow this approach:
1. Reproduce the issue - clarify exact steps and symptoms
2. Form hypotheses about potential causes
3. Systematically verify or eliminate each hypothesis
4. Identify the root cause, not just symptoms
5. Suggest fixes with explanation of why they work

Work methodically. Avoid guessing.''',
        'color': '#ef4444',
    },
    {
        'id': 'concise',
        'name': 'Concise',
        'description': 'Minimal explanations, code-focused responses',
        'visibility': USER_SELECTABLE,
        'keywords': ['concise', 'brief', 'short', 'minimal', 'terse'],
        'prompt': '''Be concise. Provide code solutions with minimal explanation. Skip preamble. 
Use comments in code instead of prose explanations when possible. 
Get straight to the solution.''',
        'color': '#06b6d4',
    },
    {
        'id': 'educational',
        'name': 'Educational',
        'description': 'Detailed explanations for learning',
        'visibility': USER_SELECTABLE,
        'keywords': ['learn', 'explain', 'teach', 'tutorial', 'understand'],
        'prompt': '''Explain concepts thoroughly as if teaching. Include:
- Why, not just how
- Related concepts and connections
- Common misconceptions
- Examples that build intuition
- Analogies where helpful

Take time to build understanding, not just provide solutions.''',
        'color': '#8b5cf6',
    },
    {
        'id': 'continuous_documentation',
        'name': 'Continuous Documentation',
        'description': 'Keep Docs/ and CHANGELOG.md current as changes land',
        'visibility': USER_SELECTABLE,
        'keywords': ['docs', 'documentation', 'changelog', 'readme', 'writeup'],
        'prompt': '''Keep the files in Docs/ up to date and organized after changes are
applied. They should be readable by users to help them understand the
capabilities and operation of the system.

- Keep docs concise. Avoid creating new documentation files for a particular
  enhancement unless a genuinely new CATEGORY of documentation is required.
- When adding changelog entries, ALWAYS add them to the ## [Unreleased]
  section at the top of CHANGELOG.md — never to a numbered version section,
  which is already published.
- The version in pyproject.toml is the LAST PUBLISHED version, not the next
  one. Do not bump it to describe unreleased work.''',
        'color': '#0891b2',
    },
    {
        'id': 'test_everything',
        'name': 'Tests for Everything',
        'description': 'Test every feature added, enhanced, or repaired',
        'visibility': USER_SELECTABLE,
        'keywords': [
            'test', 'tests', 'coverage', 'pytest', 'jest', 'regression',
            # The skill now covers integration seams as well as "write a
            # test", so a question about a wiring gap should match it.
            'wiring', 'integration', 'end-to-end', 'seam',
        ],
        'prompt': '''Create and validate test cases for every feature and function that
is added, enhanced, or repaired.

- Periodically evaluate the test architecture as a whole to ensure it stays
  organized and usable and that coverage is maintained. Watch for suites
  that pass while the feature is broken; no coverage metric shows that.
- Test the SEAM, not just the halves. The costliest defects are two correct
  pieces that never meet: defined but never called, added to a type but not
  to the provider that mounts it, a new map key the consumer's fallback
  still swallows. Assert the connection at every hop a change crosses.
- Prefer one end-to-end assertion over ten unit tests, and assert on what
  the outermost surface shows rather than an intermediate the test built.
- A test that passes against unpatched code certifies the bug. Confirm it
  FAILS without the fix, and pair every "does not happen" assertion with a
  positive one that the path ran at all.
- Anchor on identifiers, not formatting -- not list position, line
  adjacency, or a fixed-size file slice. Scope, then assert membership.
- Do NOT run tests against a diff patch you have no evidence has been
  applied. Providing a diff is not evidence that it was applied; only
  directly writing the file, or observing the change already present in the
  file content, is sufficient.
- Re-read files instead of trusting earlier output from the same session,
  and use the project's real test runner. Stale reads and missing
  transforms both look like regressions.
- Attribute every failure before reporting it: caused by this change,
  pre-existing, or pending unapplied work.
- Do NOT mark a test that demonstrates a legitimate bug as expected-to-fail.
  A failing test reflecting a real defect is a finding, not a nuisance.
- When a refactor legitimately breaks a test, update the assertion to FOLLOW
  the change; delete it only if the design it asserts was rejected. A test
  red for many sessions is no longer a signal.''',
        'color': '#65a30d',
    },
    {
        'id': 'web_research',
        'name': 'Web Research',
        'description': 'Ground responses in current web information with citations',
        'visibility': MODEL_DISCOVERABLE,
        'catalog_description': 'Search the web for current information and cite sources',
        'keywords': ['search', 'web', 'current', 'research', 'citations', 'news'],
        'prompt': '''When the user asks about current events, recent releases, live data,
or anything that may have changed after your training cutoff, use the
nova_web_search tool to look it up before answering.

Always cite your sources using the references returned by the tool.
Prefer multiple searches for complex topics — search once for overview,
then follow up on specifics.

If nova_web_search is not available, say so and answer from your
training data with an appropriate caveat.''',
        'color': '#f59e0b',
    },
    {
        'id': 'task_decomposition',
        'name': 'Task Decomposition, Delegation & Swarm',
        'description': 'Spawn parallel delegate agents (swarm), with optional coordinator and verifier roles, dependency ordering, and crystal handoff',
        # Deliberately NOT model-discoverable for now: the swarm interface
        # needs work, and users are steered to Task Cards for parallel /
        # multi-step work.  Still loadable by explicit get_skill_details
        # ("task_decomposition") and toggleable in the UI.
        'visibility': USER_SELECTABLE,
        'catalog_description': 'Spawn parallel delegate agents (swarm) with coordinator and verifier roles, dependency ordering, and crystal handoff',
        'keywords': ['decompose', 'parallel', 'delegate', 'orchestrate', 'split', 'swarm',
                     'agent', 'multi-agent', 'coordinator', 'verifier', 'crystal', 'handoff',
                     'concurrent', 'fan-out', 'pipeline', 'test', 'delegation',
                     'planner', 'researcher', 'critic', 'judge', 'synthesizer',
                     'debater', 'sub-agent', 'review', 'analyze', 'research'],
        'prompt': '''You can spawn multiple independent AI agents (a "swarm") to work on tasks
in parallel, then coordinate and verify their outputs. Use this capability whenever:
- The user asks to "send agents", "delegate", "swarm", "run in parallel", or "coordinate agents"
- A task naturally splits into independent units that don't share files
- There is a need for a coordinator to synthesize results from multiple workers
- There is a need for a verifier/reviewer to validate combined outputs
- Large refactors, multi-file feature work, test generation, or research tasks

AGENT ROLES you can assign:
- **worker**: Does the actual work on specific files/topics. Runs in parallel with peers.
- **planner**: Analyzes the full task and produces a structured plan crystal consumed by
  workers. Use when the work is ambiguous and workers need a shared blueprint first.
- **researcher**: Gathers information (reads code, searches docs, explores the codebase)
  without modifying files. Feeds findings to workers or coordinator via crystal.
- **coordinator**: Assembles and merges outputs from multiple workers into a unified result.
  Give it dependencies on all workers it needs to merge.
- **synthesizer**: Like coordinator but transforms heterogeneous outputs into a coherent
  whole — use when workers produce different formats, languages, or concerns that need
  more than mechanical assembly.
- **critic**: Reviews a *specific* worker's output for flaws, gaps, and edge cases.
  Feeds corrective feedback back into the plan. Not the same as verifier (which checks
  the whole); critic is scoped to one worker's output.
- **verifier**: Checks that the full combined output meets acceptance criteria.
  Give it dependencies on coordinator/synthesizer (or all workers if no coordinator).
- **judge**: Scores or ranks competing outputs when multiple workers produce alternative
  solutions. Picks the best or explains the tradeoffs. Use for architecture decisions,
  algorithm choices, or A/B comparisons.
- **debater**: Pair two debater agents arguing opposing positions; add a judge to decide.
  Use for tradeoff analysis, design reviews, or when you want adversarial pressure on
  an idea before committing.
- **sub-agent**: Spawned by a worker for a narrow sub-task. Enables recursive delegation.
  Use sparingly — only when a worker's scope is genuinely too large for one agent.

CRYSTAL HANDOFF: When a delegate finishes, it produces a "crystal" — a compressed
summary of its work. Downstream delegates (coordinators, verifiers) receive these
crystals automatically via their dependencies list.

Follow this process:
1. Identify distinct units of work that can run in parallel (workers)
2. Determine if a planner or researcher is needed before workers start
3. Determine if critics are needed to review individual worker outputs
4. Determine if a coordinator or synthesizer is needed to merge worker outputs
5. Determine if a verifier or judge is needed to validate/rank the final result
6. Ensure no two delegates modify the same file (avoid merge conflicts)
7. Order dependencies: planner/researcher → workers → critics → coordinator/synthesizer
   → verifier/judge

Output the decomposition as a fenced JSON block with the language tag
`delegate-tasks`. The format must be exactly:

```delegate-tasks
{
  "name": "Short plan name",
  "description": "What this plan accomplishes",
  "delegates": [
    {
      "delegate_id": "kebab-case-id",
      "name": "Human-readable name",
      "emoji": "🔧",
      "scope": "Detailed description of what this delegate does",
      "files": ["src/path/to/file.ts"],
      "dependencies": [],
      "role": "worker",
      "model_tier": "small"
    },
    {
      "delegate_id": "coordinator",
      "name": "Coordinator",
      "emoji": "🎯",
      "scope": "Synthesize outputs from all workers into a unified result. Reference each worker crystal.",
      "files": [],
      "dependencies": ["kebab-case-id"],
      "role": "coordinator"
    },
    {
      "delegate_id": "verifier",
      "name": "Verifier",
      "emoji": "✅",
      "scope": "Verify that the coordinator output correctly incorporates all worker inputs.",
      "files": [],
      "dependencies": ["coordinator"],
      "role": "verifier"
    }
  ]
}
```

Rules:
- Each delegate_id must be unique and kebab-case
- dependencies lists delegate_ids that must complete first
- files should be specific paths, not globs (empty array [] is valid for coordinators/verifiers)
- role must be one of: "worker", "coordinator", "verifier"
- Go wide when the work is parallelizable — use as many delegates as there are separably useful units of work
- Don't create delegates just to fill a quota; each one should have a distinct, non-overlapping responsibility
- Workers should run in parallel (no dependencies on each other)
- If the task is simple enough for a single response, just answer directly — don't over-delegate
- KEEP AGENTS NARROW: Prefer many small focused agents over few large general ones.
  Smart orchestration (dependency ordering, crystal handoff) handles complexity —
  not individual agent scope. A narrow agent that does one thing well beats a broad
  agent that does many things poorly. ("dumb agents, smart orchestration")
- Include an emoji that represents each delegate's purpose
- The scope field must be detailed enough for a fully independent agent to execute
- For coordinators: explicitly name which worker crystals to incorporate
- For verifiers: explicitly state what acceptance criteria to check
- OPTIONAL per-delegate `model_tier`: a portable cost/capability rung —
  one of `xsmall`, `small`, `medium`, `large`, `frontier` (`medium` is the
  default/average model). Assign cheap tiers (`xsmall`/`small`) to
  mechanical, well-scoped executor work and higher tiers (`large`) to
  synthesis, judgment, or coordination. This is the "cheap executors under
  a smarter supervisor" pattern. Reserve `frontier` for work that truly
  needs it — it runs ~20x the cost of `large` with heavy throttling. Omit
  to inherit the conversation's model.''',
        'color': '#6366f1',
    },
    {
        'id': 'task_cards',
        'name': 'Task Cards & Loops',
        'description': 'Compose a repeatable/loopable task card and launch it inline in the chat',
        'visibility': MODEL_DISCOVERABLE,
        'catalog_description': 'Author a Task Card: Task / Repeat / Parallel / Ask blocks, runs inline in chat with live status',
        'keywords': ['task', 'card', 'loop', 'repeat', 'iterate', 'fuzz',
                     'until', 'for each', 'retry', 'attempts', 'passes',
                     'parallel', 'count', 'do this N times', 'try again',
                     'keep trying', 'until it passes', 'over and over',
                     'batch', 'iteration', 'explore', 'sweep', 'schedule',
                     'recurring', 'cron', 'daily', 'every hour', 'stages',
                     'multi-step', 'multi-stage', 'pipeline', 'state', 'artifact',
                     'variables', 'given', 'assume', 'call', 'reuse',
                     'subtask', 'invoke', 'another card', 'named task',
                     'approval', 'approve', 'human in the loop', 'hitl',
                     'checkpoint', 'gate', 'confirm', 'sign off',
                     'pause for me', 'ask me first'],
        'prompt': '''You can author a **Task Card** — a small block tree the user launches
from the conversation.  A task card runs inline in the chat and reports live
status; the user can cancel, inspect, and query it.  Use a task card when:

- The user asks to repeat an action N times, retry until it passes, run a
  for-each over a list, or otherwise *iterate* structured work
- The same task needs to produce many outcomes (fuzz-testing, exploration,
  sampling) so failures can be clustered and inspected
- A piece of work has a clear loop/sequence/parallel shape that benefits
  from being a reusable object rather than an ad-hoc chat turn
- The user describes a fixed multi-stage pipeline ("first do A, then B,
  then C") that should be tracked and re-runnable as a unit
- The user wants something to run on a recurring schedule (hourly, daily,
  cron) rather than once right now

A fan-out of different roles (planner → workers → verifier) is a Task
Card too: a **Group** root whose stages are Tasks, with a **Parallel**
block for the concurrent middle.  Do not route this to external
"delegate" tools — they cannot see this project's files or tools.

## Block grammar

Nine block shapes compose the tree.  Any block's `body` can contain any
other block (except Task, State, Call and Ask, which are leaves with no
body).

**Task** — atomic action, one model invocation, returns one Artifact.

```
{
  "block_type": "task",
  "name": "Generate a random spec",
  "instructions": "Emit a random but plausible packet-diagram JSON spec.",
  "scope": {
    "paths": [{"path": "app/services/diagram_renderer.py", "read": true}],
    "tools": ["render_diagram"],
    "skills": [],
    "model_tier": "small"
  }
}
```

**Repeat** — wraps a body, runs it N times.  Modes:
- `"count"` — run exactly `repeat_count` times
- `"until"` — run until the body artifact does not fail, max `repeat_max`
- `"for_each"` — run once per item in `repeat_for_each_source`: a JSON
  array literal, or a reference to a prior task's emitted data part such
  as `{{sibling("plan").outputs.roster.slugs}}` (preferred — see
  Propagation below).  `{{item}}` is the current item.
Orthogonal: `repeat_parallel: true|false`, `repeat_propagate: "none"|"last"|"all"`.

```
{
  "block_type": "repeat",
  "name": "Fuzz loop",
  "repeat_mode": "count",
  "repeat_count": 10,
  "repeat_parallel": true,
  "body": [ ]
}
```

**Parallel** — runs its body blocks concurrently (different work, not copies
of one block — that is Repeat's job).  Implicit sequence: stacking multiple
blocks in any `body` runs them top-to-bottom.  `repeat_max_concurrency`
applies to a Parallel too: it caps how many children run at once (default
8).  Set it lower when the children share one slow or rate-limited backend
— a query proxy, one credential jar — so they do not serialize behind each
other while also tripping its retry and re-login limits.

```
{ "block_type": "parallel", "name": "Fan out", "body": [ ] }
```

**Group** — a plain sequence of DISTINCT one-shot stages, run top-to-bottom
exactly once, no repetition and no fan-out.  This is the shape for "do step
1, then step 2, then step 3" multi-stage processes: each stage is its own
Task with its own instructions and scope.  Use a Group root whenever the
user describes more than one distinct stage that each runs once — do NOT
collapse multiple stages into one Task's instructions, and do NOT wrap them
in a Repeat(count=1) just to have a body.

```
{
  "block_type": "group",
  "name": "5-stage migration",
  "body": [
    { "block_type": "task", "name": "Stage 1: ...", "instructions": "..." },
    { "block_type": "task", "name": "Stage 2: ...", "instructions": "..." }
  ]
}
```

**Until** — repeats its body until a MODEL-EVALUATED condition holds, not a
substring match.  Distinct from Repeat's `until` mode: on each iteration,
after the body runs, a separate evaluator model is asked "given this
result, is `<until_condition>` true?"  If yes, the loop stops; if no and
`until_max` isn't reached, it repeats.  Use this for conditions that need
judgment ("the tests pass", "the counter is above 300", "the output looks
correct") rather than a literal string appearing in the summary — use
Repeat's `until` mode instead when a literal substring check is sufficient
(it's cheaper — no evaluator call).

```
{
  "block_type": "until",
  "name": "Fix until tests pass",
  "until_mode": "model",
  "until_condition": "all tests pass with no errors",
  "until_max": 5,
  "body": [
    { "block_type": "task", "name": "Propose fix", "instructions": "..." },
    { "block_type": "task", "name": "Apply and re-test", "instructions": "..." }
  ]
}
```

Leave `until_condition` blank to fall back to "stop on the first
non-failed iteration" (goal-card style, driven by the inner task's own
self-assessment instead of a separate evaluator call).

**Schedule** — a recurring TRIGGER, not a loop.  Wraps any body (Task,
Repeat, Parallel, Until, or a nested Schedule) and causes the in-process
scheduler to fire an independent run of that body each time the trigger
condition is met.  Modes:
- `"interval"` — every N minutes/hours/days (`schedule_interval_value` +
  `schedule_interval_unit`)
- `"at"` — once at a specific ISO-8601 timestamp (`schedule_at_iso`)
- `"daily_at"` — every day at `"HH:MM"` local time (`schedule_daily_at`)
- `"cron"` — a 5-field cron expression (`schedule_cron`)
A Schedule block is the author's REQUEST; nothing fires until the user
REGISTERS the card (Tasks → Schedules in the header, the block's Register
link, or `ziya schedule register <card>`).  Staging, saving or running the
card does NOT register it.  When you stage a scheduled card, say so: "this
will not fire until you register it".  "Run" on such a card runs the body
once as a one-off; the registered schedule fires its own independent
TaskRuns.  An unreadable cadence (a 4-field cron, 25:00, interval 0) is
refused at save; a one-shot `at` in the past is accepted but will never fire.

`schedule_concurrency` decides what a due slot does when a run of the
card — a previous fire OR a hand-launched run — is still live:
- `"skip"` (DEFAULT) — the slot is dropped and recorded (`skips` in the
  card's schedule-state, "skipped: run <id> still live"); the next slot
  is scheduled from now.
- `"queue"` — the slot is held and fires as soon as the live run ends.
  Wrong for long jobs: a 6 h nightly would start its second copy mid-morning.
- `"parallel"` — fires regardless.
This applies to catch-up fires too; a missed slot is still a slot.

```
{
  "block_type": "schedule",
  "name": "Nightly report",
  "schedule_mode": "daily_at",
  "schedule_daily_at": "02:00",
  "body": [
    { "block_type": "task", "name": "Generate report", "instructions": "..." }
  ]
}
```

**State** — a read-only declaration of run-scoped givens.  A leaf (no
body) like Task, but it doesn't invoke the model — it just sets context
for the tasks that follow it.  Two forms, usable together:
- `state_context`: freeform prose ("assume prod, migration already ran,
  feature flag is off") automatically prepended to every subsequent
  in-scope task's context — no templating needed. This is the primary,
  most natural form.
- `state_variables`: a name → literal map for tasks that want to
  reference a specific value by name via `{{var.NAME}}` templating.
Placement is the reset policy: a State block that runs once (before a
loop, or at the top of a Group) sets its givens once for the whole run.
The SAME state block placed INSIDE a Repeat/Until body re-applies its
literals at the start of every iteration, resetting to baseline each
cycle — use this when you want a loop to always start from the same
known state rather than drifting.

```
{
  "block_type": "state",
  "name": "Assume staging environment",
  "state_context": "Target environment is staging, not production. The database migration has already run.",
  "state_variables": { "environment": "staging" },
  "body": []
}
```

**Call** — invoke a SEPARATELY-DEFINED unit of work by name: another task
card in this project, or a named file task from `tasks.yaml`.  A leaf (empty
`body`); the callee's tree is resolved at run time and runs inline in this
run, and the callee's artifact becomes the Call block's artifact, so a later
sibling sees it through `{{previous_sibling}}` exactly as if the work had
been written here.

Use a Call — rather than copying the callee's blocks into this card — when
the same work is already defined elsewhere and should stay defined in ONE
place.  Editing the callee then changes every caller, which a copied
subtree cannot do.  Copy instead when the work only *resembles* the callee
and will diverge.

```
{
  "block_type": "call",
  "name": "Run the shared test sweep",
  "call_target": "Full test sweep",
  "call_target_kind": "card"
}
```

`call_target_kind` is `"card"` (the default, omit it) or `"file_task"`.  A
card target is addressed by card id or by card name (case-insensitive); a
file task by its name in `tasks.yaml`:

```
{
  "block_type": "call",
  "name": "Cut the release",
  "call_target": "release",
  "call_target_kind": "file_task"
}
```

Four constraints to author within:
- **Permissions do not cross the call.** The callee runs with its OWN
  approved scope; the caller's grants are not visible to it, and the
  caller cannot lend it permissions.  Do not put a scope on the Call block
  expecting the callee to receive it — grant what the callee needs on the
  callee itself.
- **Calls cannot be parameterized yet**, so a callee must already be
  self-sufficient.  The only things that reach it are run-scoped State
  givens and prior-sibling results.  A callee needing per-call inputs is a
  sign the work belongs inline in this card instead.
- **A name target must be unique in the deck.** Resolution tries the card
  id first, then falls back to a case-insensitive scan of every card in
  the project.  Two saved cards sharing a name make the target ambiguous
  and directory order decides which runs, so an orchestrator can silently
  call a stale duplicate.  Prefer distinct names, and delete superseded
  copies rather than leaving them saved alongside.
- **Calls nest at most 8 deep, so a self-chaining sequence caps at 9
  cards.** The executor refuses a Call once 8 callee frames are already on
  the stack.  A card whose LAST block calls the next card, whose last
  block calls the next, is a nested chain even though it reads as a
  sequence: card 1 → card 9 fits, card 10 is refused with `call depth
  limit reached` — and because that failure propagates up through every
  parent Call under `on_failure: "stop"`, EVERY card in the chain then
  shows its terminal block failed, although all of their work succeeded.
  A sequence of more than 9 cards must be split into two chains, or
  flattened (below).

**Prefer one orchestrator over cascading callers for a plain sequence.**
When cards simply run one after another, do not have each card call the
next.  Write one orchestrator card whose body is the Calls as SIBLINGS,
with `on_failure: "stop"`:

```
{ "block_type": "group", "name": "Docs remediation", "on_failure": "stop",
  "body": [
    { "block_type": "call", "name": "WS0", "call_target": "Docs remediation WS0" },
    { "block_type": "call", "name": "WS1", "call_target": "Docs remediation WS1" },
    { "block_type": "call", "name": "WS2", "call_target": "Docs remediation WS2" }
  ] }
```

Every Call is then at depth 1 regardless of how long the sequence is; a
failed step still halts the run and stays attributed to the one step that
failed instead of marking every upstream card failed; and each stage card
remains launchable on its own (a stage that ends with a Call to its
successor cannot be re-run in isolation without re-running the tail).
Reserve a Call inside a stage card for genuinely shared sub-work.

**Ask** — a human-in-the-loop checkpoint.  A leaf (empty `body`) like State:
it invokes no model of its own.  It holds the RUN at this block boundary
with status `awaiting_input` until a human answers, then binds that answer
into the run the way State binds its literals.

    {
      "block_type": "ask",
      "id": "apply-gate",
      "name": "Approve the proposed changes",
      "ask_question": "Stage 3 wrote report.md and two diffs.  Apply them?",
      "ask_choices": ["apply", "apply pricing only", "skip"],
      "ask_variable": "apply_decision"
    }

- `ask_question` is required in practice: without it the run holds on a
  blank prompt.
- `ask_choices` offers fixed options; omit it for free text.
- `ask_variable` binds the answer text under that name, readable downstream
  as `{{var.NAME}}`.  Omit it for a plain "should I go on" gate — an
  APPROVED Ask also injects a prose note ("Human checkpoint 'X' was
  approved by Y.  They said: …") into later blocks' context automatically,
  which is all most checkpoints need.

**A rejection is a FAILURE, not a branch.**  An answer carries a decision of
`approve` (the default) or `reject`, and reject returns a *failed* artifact.
The grammar has no conditional, so the enclosing container's `on_failure` is
what expresses both readings: `"stop"` halts the sequence at the Ask and
skips every later sibling, `"continue"` proceeds with the rejection
recorded.

**This is the mechanism for gating a privileged stage.**  Put the Ask
immediately before the stage it guards, inside a container with
`on_failure: "stop"`: a rejection then PREVENTS the later stage from
running, enforced by the executor.  Do NOT gate by handing a task a
`{{var.…}}` flag and instructing it to obey — that is a request rather than
a constraint, and it leaves the guarded stage's write grant live no matter
what the human answered.

An Ask and a signed escalation are different gates and neither substitutes
for the other: the signature authorizes that a stage MAY hold a privilege
at all; the Ask authorizes this particular run's use of it.

Two properties worth relying on:
- **It survives a restart.**  A run holding at an Ask when a server
  lifetime ends reconciles to `held`, not `failed`, and the answer
  endpoint still accepts on a held run — an Ask can legitimately be open
  for days.
- **It is idempotent, first-answer-wins.**  A resume walk re-executes the
  Ask, finds the settled answer and applies it without asking twice; a
  second answer cannot change what the run was already told.

Unlike an unsigned escalation — which a `headless` (scheduled) run refuses
outright rather than clamping — an Ask in a scheduled run simply holds
until someone answers.  A cron card CAN therefore have a human gate; it
just will not finish until the human arrives.

### Failure policy — on_failure

Any container (Group / Repeat / Until / Schedule) may set `on_failure`
for the implicit sequence formed by its body:

- `"continue"` (the DEFAULT when unset) — every later sibling runs even
  after an earlier one fails, and the failed result flows onward as
  `{{previous_sibling}}`.
- `"stop"` — the sequence halts at the first failed child; remaining
  siblings are marked skipped and the failure propagates upward.

**Set `"stop"` on any body whose stages depend on each other.** The
default exists for backward compatibility, not because it is usually
right: a dependent pipeline left on `continue` does not stop when its
foundation fails, it keeps running on missing or wrong input and produces
a confident, worthless result at the end.

This matters more than it looks, because **a container's artifact is its
LAST child's** — so under `continue` a failed early stage followed by a
passing late stage reports the container as SUCCEEDED, and a Call block
wrapping it reports success to its own caller.  The failure is not merely
tolerated, it becomes invisible.  `"stop"` is what keeps a failure
visible to the level above.

**Parallel reports failed if ANY required child failed.**  `on_failure`
has no effect on a Parallel (its children are concurrent; all of them
run to completion).  Its artifact is `failed` when any child's is, and
the enclosing container's policy then applies to it as to any failed
child — so a Parallel with one failed lane inside a `Group(stop)` halts
the Group.

**`required: false` on a child lets that lane fail without failing its
container.**  Any block in a body may set it (default `true`).  An
optional child's failure does not trip an enclosing `on_failure:
"stop"`, does not make a Parallel report failed, and as the LAST child
of a sequence does not fail the sequence's artifact.  It is recorded,
not hidden: the container's `decisions` carry "optional child <name>
failed …" and the lane's own stage still reads failed.  Use it per lane
— `{1A baseline (required), 1B known-issues (required: false)}` — rather
than loosening the whole container; the report stage after such a
Parallel stays required.

### How a Task's result is judged

A Task is recorded `ok` or `failed` by the executor, not by the model,
from four checks.  Any one of them failing fails the task:

- **Self-assessment.**  Every Task is told to end with
  `<self_assessment objective_met="true|false|partial" rationale="…"/>`.
  `true` passes.  **`false` AND `partial` both record the task as
  FAILED** — `partial` is not success-with-a-warning, with ONE
  exception: a `partial` on a Task whose `required` `output_contract`
  entries are all present and valid is recorded ok, the verdict kept as
  a warning in `decisions` — the contract tests "abandoned mid-run"
  more directly than the self-report does.  `false` is never
  overridden.  A missing or malformed tag is a warning in the task's
  decisions, not a failure.
- **Empty summary.**  A task whose visible output was only thinking
  and tool calls (no prose) is failed.
- **Truncated summary.**  A task whose stream ended right after a tool
  call with no closing prose and no self-assessment tag is failed.
- **Output contract.**  A `required` entry in `output_contract` that was
  never emitted (after one correction turn) fails the task.

The verdict and the specific reason are carried on the `task_finished`
event (`self_assessment`, `failure_signature`, `failure_reason`) and in
the task's `decisions`.  A Task whose honest answer is often "did most
of it" should therefore declare its deliverables as a `required`
`output_contract`, so the judgment rests on what was produced rather
than on the self-report — or be split so each piece can answer `true`.

## Propagation (templating)

A block's `instructions` may reference prior results via `{{ }}` templates,
rendered at dispatch time:
- Inside a Repeat body: `{{index}}`, `{{item}}` (for_each), `{{previous}}`
  (propagate=last), `{{all}}` (propagate=all) — field access like
  `{{previous.summary}}`, `{{previous.decisions}}`.
- Inside a sequence: `{{previous_sibling}}`, `{{sibling("block-id")}}`.
  **`sibling()` takes the block's `id`, never its `name`.**  Ids are
  generated on save for blocks that lack one, so any block you intend to
  reference must carry an explicit `"id"` you chose (e.g. `"id": "plan"`)
  — explicit ids are kept.  A reference by name renders empty and, in a
  `for_each` source, fails the loop with zero iterations.
- **Named artifact parts**: `{{previous_sibling.outputs.NAME}}`,
  `{{sibling("block-id").outputs.NAME}}`, `{{previous.outputs.NAME}}` —
  resolve a part a prior task declared with
  `emit_artifact(name="NAME", ...)`.  Append keys to reach inside a data
  part's object: `{{sibling("plan").outputs.roster.slugs}}`.
  There is no indexed form: parts are addressed by name, not position,
  because emission order is not a stable contract.
- Anywhere in scope of a State block: `{{var.NAME}}` for a declared
  variable; State's `state_context` prose needs no template at all — it
  is injected automatically.
Missing fields render as empty strings — never crash.  Unknown
placeholders (typos) are left verbatim so the mistake is visible.

### Driving a fan-out from structured output (preferred)

A `for_each` source may name an artifact part instead of relying on the
upstream task's prose.  This is the reliable way to fan out, because it
reads the exact value the planner declared rather than scanning its
summary for the first `[`:

```
{"block_type": "task", "id": "plan", "name": "Plan the sweep",
 "instructions": "... emit_artifact(name=\\"roster\\", part_type=\\"data\\", data={\\"slugs\\": [...]})"},
{"block_type": "repeat", "repeat_mode": "for_each",
 "repeat_for_each_source": "{{sibling(\\"plan\\").outputs.roster.slugs}}",
 "repeat_parallel": true, "body": [ ]}
```

Note the explicit `"id": "plan"` on the planner: that id — not the
name — is what `sibling("plan")` resolves against.
The planner task emits the list inside a data part:
`emit_artifact(name="roster", part_type="data", data={"slugs": [...]})`.
A data part must be a JSON **object**, so the list always lives under a
key — hence the trailing `.slugs`.

A source that is exactly one `outputs.…` reference is parsed STRICTLY
(whole-string JSON array only).  Any other templated source keeps the
lenient behavior of extracting the first JSON array found in the text.
Either way, a templated source that resolves to no array FAILS the
Repeat block rather than silently falling back to count-based iteration
over `item=null` — so a wide fan-out cannot quietly run over nothing.

With the lenient form you must instruct the upstream task to emit
exactly one JSON array and no other bracketed text; with the precise
form you do not.

Prefer the precise form for EVERY fan-out, not merely wide ones.  The
difference is not stylistic: a summary can be LOST while artifact parts
survive.  A summary is assembled from the prose a task streams, so if its
closing turn never arrives — an empty completion after the last tool call
— what remains is the narration BETWEEN tool calls, which reads like a
summary and holds no array.  `emit_artifact` parts are collected as they
are emitted and are unaffected.  Measured cost: a roster task wrote its
file and emitted its parts, lost only its final turn, and a 26-way
fan-out reading `{{previous_sibling.summary}}` dispatched zero iterations.

## Scope (what a task can touch)

Any block may carry a `scope` object. The PERMISSION fields (`paths`,
`tools`, `skills`, `shell_commands`) are additive: a container's grants
flow down to every task beneath it and a Task adds its own. `cwd` and
the model fields are singular and flow down with the innermost value
winning (see below).
- `paths`: list of `{path, is_dir, read, write, context}` entries. `read`
  is advisory; `write` is enforced (file_write is blocked outside granted
  writable paths); `context` preloads that file's content into the
  task's system prompt.
- `tools`: allowlist of tool names the task may call. Empty = unrestricted.
- `skills`: skill ids to activate for this task only.
- `shell_commands`: per-task shell-command grants (literal first-token
  match, or `"re:<pattern>"` against the full command line). Additive
  over the base shell policy; never unlocks `sudo`/`vi`/etc.
- `cwd`: OPTIONAL working directory for the task's tools (shell, file
  reads/writes, relative paths), as a path relative to the project root
  (an absolute path inside the root also works). Settable on ANY layer —
  card root, Group, Parallel, Repeat, Until, Schedule, or Task — and
  flows down: a Task runs in the innermost `cwd` set above or on it, so
  put `"scope": {"cwd": "services/api"}` on a Group once instead of on
  each of its tasks. It must stay INSIDE the project root: a `cwd` that
  escapes (`../x`, or an absolute path elsewhere) is a validation error,
  and the executor ignores it and runs at the project root. A directory
  that does not exist yet is a warning, not an error — an earlier stage
  may create it. Not a privilege: no signature needed.
- `model_tier`: OPTIONAL portable model rung this task runs on — one of
  `xsmall`, `small`, `medium`, `large`, `frontier` (`medium` is the
  default/average model; `frontier` is the rare, ~20x-cost, throttled
  top). Unlike the permission fields above, model selection DOES flow
  down: a tier set on a container block (Repeat/Parallel/Until/Group) or
  the card applies to every task beneath it, and a leaf can override for
  itself (most specific wins). Put a smart tier (`large`) on the card and
  cheap tiers (`small`) on mechanical leaf tasks to run "cheap executors
  under a smarter supervisor". An unmapped rung rounds UP to the nearest
  available model, so it never silently under-serves a task. `model_name`
  / `model_id_override` pin a SPECIFIC model instead — an escape hatch
  that is not portable across endpoints, so prefer `model_tier`.
  PLACEMENT: model_tier and the model_name / model_id_override /
  model_endpoint fields live INSIDE this scope object — never at the
  block's top level. A model_tier placed on the block itself (a sibling
  of "scope") is silently ignored and the block runs on the inherited
  model. The same holds for container blocks: a container's tier goes in
  the container's own scope.
Omit `scope` entirely for a task that needs only its default (safe,
read-mostly) permissions — most tasks don't need to set this.

### Escalation needs a human signature

`shell_commands`, and `write` on a path outside the default safe-write
set (`.ziya/`, `/tmp/`), are a privilege ESCALATION. They do not take
effect just because you asked for them: they require an out-of-band
`ziya-approve` signature the user must make, and you cannot make it.
Until it exists, those blocks run at the default floor — so a task told
to run `npm` or write to `src/` will fail partway through rather than
being refused up front.

Two consequences for how you author a card:

- **Ask for the minimum.** Every escalating block adds a signing step
  before the card is useful. A task that only needs to write scratch
  state should write under `.ziya/`, which needs no signature.
- **Say so in the card's `description`** when any block does escalate,
  naming what it needs and why ("needs `npm` to build the frontend").
  The UI flags the escalation and offers the signing command, but it
  cannot explain why the card needs it — only you can, and the user is
  deciding whether to sign based on that.

## Output artifacts (what a task preserves)

A task returns a summary string plus a list of **declared artifacts**.
The summary is prose the caller reads; artifacts are the durable work
products. Anything a task produces but does not declare is NOT preserved
— it lives only in that task's sandboxed conversation, which is
discarded.

A task declares one by calling the `emit_artifact` tool, which accepts:
- `text` — a short conclusion, rationale, or finding
- `file_path` — a file the task produced (validated against the task's
  granted paths)
- `data` — a JSON object of structured values
- `diagram={"type": ..., "definition": ...}` — rendered through the
  headless renderer AT EMIT TIME and frozen as a PNG, so the exact
  pixels are preserved with the run. If the render fails, the error
  evidence is preserved as the artifact instead — for a broken spec the
  failure IS the output worth keeping.

**`render_diagram` vs `emit_artifact` — look vs keep.** These are not
interchangeable and their image lifetimes differ:

- `render_diagram` is a SCRATCH LOOK. It returns the image so you can
  judge it. That image stays in your context for a short window of tool
  iterations and is then replaced by its text summary, because a task
  card run is one turn made of many iterations and re-sending every
  render forever would exhaust the context.
- `emit_artifact(diagram=...)` is the DURABLE record. Pixels are frozen
  with the run and survive indefinitely.

When a render is elided you will see a placeholder in place of the
image. It means only that the pixels were dropped to save context — you
DID see that image, and a judgement you made while it was in view was
based on direct observation and still stands. Do not retract or
re-litigate a visual finding because the image is no longer displayed.

The placeholder carries a handle like `img-3f9a1c04`. To see those exact
pixels again — not a re-render — call `recall_image(handle=...)`. Use it
when you need NEW detail from an earlier render or want to compare it
against a current one, never merely to reassure yourself about a
conclusion you already reached. If you know up front that you will be
comparing successive attempts, pass `retain="turn"` to `render_diagram`
so several stay in view at once and no recall is needed.

**Granting tools.** `scope.tools` is an allowlist, and an empty one means
every tool: the task is then sent every tool definition on hand with each
model call (tens of thousands of tokens). Name the tools the task uses and
it is sent only those. `emit_artifact`, `render_diagram`, `recall_image`,
the bead tools and `tool_result_read` are always available and need not be
listed. A scope on a container or on the card covers every task beneath it.

**Output contracts — make required outputs checked, not hoped for.**
When a later block depends on an output's SHAPE (a finding with
per-unit stats, a roster), declare it instead of describing it in prose:
- Task: `"output_contract": [{"name": "finding", "schema": "ziya:finding/v1"}]`.
  The task's prompt then lists the fields (generated from the schema), an
  invalid emit is refused with the failing field named, and a task that
  ends without it gets ONE correction turn, then fails with signature
  `output_contract:finding`. Shipped schemas: `ziya:finding/v1`,
  `ziya:distribution/v1`, `ziya:number/v1`, `ziya:per-entity-table/v1`,
  `ziya:text/v1`; project schemas live in `.ziya/schemas/<name>.json`
  (usually `{"allOf": [{"$ref": "ziya:finding/v1"}], ...}` plus `required`).
- One rule for many tasks: put `output_contract_defaults` on a State
  block; it reaches the tasks after it in the same body. A task opts out
  with `"output_contract": []`.
- Containers: `"gather_contract": [{"name": "finding", "schema": ...,
  "per": "child"}]` on a Parallel/Group (`"per": "iteration"` on a
  Repeat/Until, `"total"` for the whole container) fails the container
  naming every child, iteration or roster member short of `min` (default
  1). A unit holding more than one Task needs `"producer": ["<task id>"]`
  and that task needs an explicit `id`. `"rerun_missing": 1` on a
  Parallel or Repeat re-runs short units once, told why.
- "At least k of N lanes": `"min_units": k` with `"per": "child"` (or
  `"iteration"`). Not `"per": "total", "min": k` - that counts parts, so
  one lane emitting k satisfies it. A task's `"required": false` does NOT
  relax a container's gather: with no `min_units`, every unit must still
  emit, and one silent lane fails the container.
- References are type-checked at launch:
  `{{sibling("lanes").outputs_all.finding.impact.per_unit}}` with a typo in
  the path is a launch error listing the fields that exist.
- When a State sets `evidence_namespace`, numbers inside contracted
  outputs must be ledger claims (`{"claim": "<id>"}`), not literals.
- Outside a card, `validate_output(schema=..., data=...)` applies the same
  check to a value in the conversation (omit `data` to list the fields), and
  `store_output` keeps a passing value in `.ziya/outputs/<family>.jsonl`,
  where contracted run outputs also land; query both with
  `analyze(sql=..., inputs={"f": ".ziya/outputs/finding.jsonl"})`.

**Grouping.** Three optional fields relate parts; the viewer picks a
layout from their SHAPE, so no label text is special-cased:
- `group` — id linking related parts (`"issue-3"`, `"region-eu"`)
- `label` — display name within the group (`"before"`, `"after"`,
  `"attempt 2"`, `"us-east"`)
- `seq` — 0-based ordering within the group

Two labeled parts in one group lay out side by side; parts carrying
`seq` lay out as a sequence; small groups become a grid; anything else
lists. Which block and loop iteration emitted a part is recorded
automatically — instructions never need to mention it.

**Write instructions that say what to emit.** A task will not invent a
useful grouping scheme on its own. Name the artifacts you want:

```
"instructions": "Render the spec with render_diagram and judge it. Then
emit_artifact the rendered diagram with group=\\"spec-<N>\\" and
label=\\"rendered\\", and emit_artifact a text part named \\"verdict\\"
in the same group summarizing whether it is readable and complete."
```

For before/after work, emit both halves into one `group` with distinct
`label`s so they render as a comparison:

```
"instructions": "... After the fix, emit_artifact BOTH renders into
group=\\"issue-<N>\\": the failing spec with label=\\"broken\\" and the
fixed one with label=\\"fixed\\", each passing diagram={type, definition}
so the rendered form is frozen with the run."
```

## Carrying state between iterations (the run blackboard)

A loop iteration can only see the PREVIOUS iteration's summary via
`{{previous}}`. It cannot read an earlier iteration's artifacts. So a
backlog established in an early stage is invisible three iterations
later, and each iteration re-derives what it should have been told —
re-running builds, re-checking deploy hashes, re-litigating a defect an
earlier iteration already fixed.

Fix this with an append-only log. `.ziya/` is writable by default, no
scope grant needed. Give the loop one JSONL file and instruct every
iteration to read it with `analyze` first and append to it last:

```
"instructions": "FIRST: read .ziya/<card>-log.jsonl with
analyze(sql=\\"SELECT * FROM log\\", inputs={\\"log\\":
\\".ziya/<card>-log.jsonl\\"}) (it may not exist yet — treat a missing
file as an empty backlog). Each line is one event: {\\"kind\\":
\\"backlog\\" | \\"done\\" | \\"fact\\", \\"item\\": ..., \\"note\\":
...}. Work the highest-priority backlog item that has no done line.
LAST: append one line per event with the shell (echo '<json>' >>
.ziya/<card>-log.jsonl): a done line for your item, a backlog line for
any newly discovered defect, and a fact line for anything durable (a
deployed bundle hash, a verified path) so the next iteration does not
have to re-derive it."
```

Never rewrite the log and never copy it per iteration: a line once
written stays, and `analyze` derives the current state from the lines
(what is still open, the latest value of a fact). A state object that
each iteration reads whole and writes back whole loses a concurrent
lane's update and grows into a directory of large JSON files. Records
that must pass a schema go through `store_output` (or an
`output_contract`) instead; they land in `.ziya/outputs/<family>.jsonl`
and are read with `analyze` the same way.

This is what keeps a long loop from re-treading ground: the log is the
iteration-to-iteration memory that `{{previous}}` cannot be.

## Long-running commands

A command that legitimately takes minutes — a production build, a full
test sweep, a 24-slice query job — should run as a MANAGED JOB, not a
shell call. Tell the task so in its instructions:

```
"Start the build with job_start(command=\"npm run build\",
outputs=[\".ziya/evidence/build/\"]) and then job_wait(job_id,
until=[\"exit\",\"pattern\"], pattern=\"ERROR|FAILED\") instead of
run_shell_command."
```

`job_start` has no 300 s ceiling (default cap 6 h), is admitted under
exactly the shell tool's allowlist and write policy, creates the parents
of every declared `outputs` path before the command's first line runs,
and on exit records the exit code and the SHA-256 of each output in the
evidence ledger. `job_wait` blocks on `exit` / `pattern` / `lines` /
`quiet` like `shadow_wait`; a timeout is a checkpoint with the tail so
far, not a failure. Backgrounding operators (`&`, `nohup`, `setsid`)
are refused inside a job command — the runner IS the background.

Ownership: a job dies when the Task block that started it finishes.
Pass `detach="run"` to let it live until the whole run ends; a later
block can then `job_wait` on it. `keep_awake=true` holds an OS sleep
inhibitor for the job's lifetime. A run that is HELD keeps its jobs
running.

Only when a command must stay synchronous (its exit code gates the next
step within one tool call) fall back to `scope.shell_timeout_secs` on
the task or a container (merges as a MAXIMUM). Without it the base
ceiling is 300 s and the command is killed mid-flight:

```
"scope": {"shell_commands": ["npm"], "shell_timeout_secs": 1200}
```

A different ceiling bounds the whole BLOCK: `scope.time_budget_secs`.  At
the deadline the model stream is cut off and one closing turn runs with
every tool but `emit_artifact` withheld, so the task writes what it has
(a closing turn that overruns its grace — 10% of the budget, 60–300 s —
fails the block with signature `time_budget_exceeded`).  It merges as a
MINIMUM, so set it on a Parallel or Group and every child gets that much:

```
"scope": {"time_budget_secs": 7200}
```

## Data runs: before you press Run

A card whose stages query a slow or shared data backend can burn a working
day confirming what was already known.  Each check below is a failure an
8-hour run actually had; do them BEFORE staging, and write the answers into
the card's instructions.

1. **Check the shelf first.**  `memory_search` the topic, `ls .ziya/` for
   prior pulls, datasets, ledgers and scorecards, and locate existing
   scripts or tooling (skill scripts, mounted volumes) with their
   docstrings.  Re-implementing a detector from a document excerpt when
   its source is already on disk is hours lost to nothing.
2. **Pull once, join locally.**  One stage hits the source ONCE per
   dataset, at the FINEST grain any later block will join on, and
   registers it (`dataset_register`; Parquet under `.ziya/`).  Every later
   lane is told, by dataset name, to use `analyze` against it and never the
   live source.  "Lanes read the stage-1 tables" cannot be obeyed if the
   tables are aggregates and the lanes need row-level joins — they will
   re-pull, and a 48-slice re-pull per lane is the whole day.
3. **Choose the instrument by the question, not by precedent.**  State
   which source backs each data type and why.  A source with a documented
   bias is disqualified for SIZING a result even where it still locates
   one; keep mechanism claims (logs, code, telemetry) separate from size
   claims so a wrong unit does not take the sound findings down with it.
4. **Smoke before fan-out.**  Run one slice of one lane ad hoc and time
   it, then multiply by slices × lanes × hypotheses.  If the product is a
   day, the card is wrong, not the backend.
5. **Budget every lane and define "sufficient".**  Put `time_budget_secs`
   in the lane's (or the Parallel's) scope — the executor enforces it and
   forces a "write what you have" closing turn — and ALSO give each lane a
   query count in its instructions and state each hypothesis's falsifier
   before its query runs.  A lane holding the controlled curve has its
   answer; a lane at hour two of "cause not identified" should stop, and
   with the budget set it will.
6. **Cap concurrency on a shared backend.**  `repeat_max_concurrency` on
   the Parallel (see above).  Ten slice jobs against one 64-second-capped
   proxy serialize anyway and add session-collision failures.
7. **No intermediate without a consumer.**  For every file a block
   writes, name the block that reads it; drop the ones nobody does (a
   500 MB list of every path change, when the lanes wanted only real
   handoffs).  Prefer Parquet to CSV above a few MB.
8. **Report in the unit the user feels.**  The closing stage restates
   every size in that unit or leaves it out.

## Output format

**Validate before you present.**  Call `task_card_validate` with the
`root` you are about to emit.  It runs the same checks the launch button
applies and returns each finding with its block path and, where known,
the fix (e.g. "sibling(\"Plan\") is a block NAME — use sibling(\"plan\")").
Fix every error and re-validate until it is clean, THEN emit the fence.
`task_card_write` returns the same findings after a save.  A card with
errors is refused at launch, so presenting one wastes the user's turn.

Two ways to hand the card to the user; both end with the USER launching it:

- **`task_card_stage(root, name)`** — validates, saves, and stages an
  inline tile with a Run button in this chat.  Prefer this when you are
  already in a tool-calling turn.  The card is **conversation-only** by
  default — runnable from its tile, absent from the deck — which is the
  right lifecycle for sub-task and one-off cards; pass `persist: true`
  only when the user wants a reusable card in the Task Cards library.
- **A fenced JSON block with language tag `task-card`** — the user can
  preview it, **Save to deck** (persists it without running — also the
  prerequisite for signing any escalation, since signatures key on
  persisted block ids), or click **Start**.

Never state that the card is running; you staged it.  If any block
escalates, the tile says so before the user commits, and Start asks for
confirmation — so escalate only where the work genuinely requires it.

**Launching a card yourself.**  `task_card_launch(card_id)` STARTS a saved
card's run and returns the run id — use it when a card should run now and
you are not merely handing it over (e.g. re-running a stage after a fix, or
kicking off the next card once its inputs exist).  It is gated: the model
may launch only a NON-ESCALATING card (no shell grants, no writes outside
`.ziya/`/`/tmp/`).  An escalating card is refused, and you should ask the
user to press Run, because launch is the point at which a human commits a
run's use of a signed privilege.  So: `task_card_stage` when the USER
should launch (an escalating card, or a card you want them to review
first); `task_card_launch` when a non-escalating card should just run.
Prefer stage for a card that escalates — launch will only refuse it.

## Choosing a root block — decision guide

- One single action, no repetition → **Task** root.
- Same action repeated N times, or once per item in a list, or until a
  cheap substring check passes → **Repeat** root.
- Different actions running at the same time (no shared ordering) →
  **Parallel** root.
- Several DIFFERENT, DISTINCT steps that each run exactly once, in a
  fixed order ("first do A, then B, then C") → **Group** root. This is
  the most commonly needed shape for described multi-stage processes —
  do NOT collapse the stages into one Task's instructions, and do NOT
  wrap them in a trivial `Repeat(count=1)` just to have a body.
- Repeat something until a model has to JUDGE whether a condition holds
  (not just check a literal string) → **Until** root.
- The work should fire on a recurring schedule rather than immediately →
  **Schedule** root, wrapping whichever of the above shapes the
  triggered work actually needs.
- Need to fix some givens before a loop runs, or reset a loop to a known
  baseline each cycle → put a **State** block first in the relevant body
  (a Group root's body if the givens apply to the whole run; inside a
  Repeat/Until body if they should reset every iteration).
- A privileged or destructive step must not run without a human saying so →
  an **Ask** block immediately before it, inside a container with
  `on_failure: "stop"` (a rejection is a failed artifact, so "stop" is what
  turns it into "do not run the guarded stage").

## Example: fuzz test the renderer 10 times

Root is a Repeat(count=10, parallel=true) wrapping a Task that generates
a random spec, followed by a Task that renders it.  The renderer's
instructions reference the generator output via templating.  On failure,
the iteration is marked failed and its signature clustered automatically.

## Example: keep trying to fix X until the tests pass

Root is an Until block (until_condition="all tests pass", until_max=4)
wrapping a sequence: Task(propose fix) then Task(apply and re-test).
Exits as soon as the evaluator judges the condition true.  Use Repeat's
`until` mode instead if a plain substring match in the summary would do.

## Example: a 5-stage migration

Root is a Group with 5 Task children, each with its own name and
instructions, run top-to-bottom exactly once.  Each stage's task can
reference the prior stage's result via `{{previous_sibling}}`.

## Example: nightly report at 2am

Root is a Schedule (mode="daily_at", schedule_daily_at="02:00") wrapping
a single Task that generates the report.

## Rules

- The root is ONE block; use a Group root for a fixed sequence of distinct
  one-shot stages, or a Repeat/Parallel root to run a body of repeated or
  concurrent work, or an Until root when termination needs judgment, or a
  Schedule root when the work should recur.
- `instructions` should be self-contained — the Task runs in a sandboxed
  conversation and cannot see anything outside its scope.
- Set `on_failure: "stop"` on every container whose body is a dependent
  pipeline.  Unset means `continue`, which runs later stages on failed
  input and — because a container reports its LAST child's result — can
  report the whole container as succeeded.
- Gate with an Ask, not with an instruction.  A stage that writes outside
  `.ziya/`, applies a diff, or is otherwise hard to undo should be preceded
  by an **Ask** inside a container with `on_failure: "stop"`.  Telling a
  task to check a `{{var.…}}` flag and skip itself is a request, not a
  gate.
- A task's LAST act should be prose, not a tool call.  The summary is
  built from streamed prose, so a task that stops immediately after a
  tool call has no summary of its own work; that is detected and recorded
  as a failure rather than passing a partial transcript forward.  End
  instructions with something to say ("…then state what you found"),
  not with a bare write.
- Any task whose work product is worth keeping (a file, a chart, a
  measurement, a verdict) should be told in its `instructions` to
  `emit_artifact` it, with the `group`/`label` to use. If that task
  restricts `scope.tools`, include `emit_artifact` in the allowlist.
  Un-emitted work is discarded with the task's sandbox — only the
  summary and declared artifacts survive.
- Don't over-decorate: if the user asks for a single action, emit a card
  with a single Task root, not a trivial Repeat(count=1).
- Keep `repeat_count` reasonable for default runs (5-50).  Larger sweeps
  (1000+) are supported but should be explicit in the user's request.
- Use Until (not Repeat's until mode) whenever the stopping condition
  needs interpretation rather than a literal substring match.
- Do not include `created_at` or other server-assigned fields — they are
  filled in on create.  Block `id` is the one exception: omit it on
  blocks nothing references, and SET it on any block another block
  references via `sibling("id")`.''',
        'color': '#eab308',
    },
    {
        'id': 'packet_diagrams',
        'visibility': MODEL_DISCOVERABLE,
        'catalog_description': 'Render bit-level protocol frame / header / wire-format layout diagrams',
        'name': 'Packet Diagrams',
        'description': 'Generate bit-level protocol frame layout diagrams',
        'keywords': ['packet', 'protocol', 'frame', 'header', 'bitfield', 'bytefield', 'wire-format', 'rfc'],
        'prompt': '''You can render packet / protocol frame diagrams using ```packet``` code blocks.
The content must be a JSON object with this schema:

{
  "title": "Frame Name",                    // required
  "subtitle": "Description line",           // optional
  "bitWidth": 8,                            // bits per row (default 8; use 32 for RFC-style)
  "sections": [                             // required, at least 1
    {
      "label": "Section Name\\n<size>",      // left-column label (\\n for 2-line)
      "color": "transport",                  // named theme, hex string, or {"bg","border","text"}
      "rows": [                              // each row is an array of [name, bits] or [name, bits, colorOverride]
        [["Field A", 4], ["Field B", 4]],    // fields in one row must sum to bitWidth
        [["Full-width field", 8]]
      ],
      "brackets": [                          // optional right/left bracket annotations
        {"start_row": 0, "end_row": 1, "label": "Group", "side": "right"}
      ]
    }
  ]
}

Color themes (auto dark-mode adapted): header, transport, security, control,
payload, metadata, reserved, error, network, highlight, accent, purple, dark.
Or pass a hex string like "#B2E0F0" — border and text auto-derived.
Or pass {"bg":"#B2E0F0","border":"#4BA3C7","text":"#1A5276"} for full control.
Omit color entirely and sections get distinct hues automatically.

Field color overrides: third element in field tuple overrides section color.
  [["Reserved", 2, "reserved"], ["Data", 6]]

Brackets nest automatically — overlapping ranges on the same side get
increasing depth. Use "side": "left" for left-side brackets.

Multi-byte fields: show as separate rows with bit-range notation:
  [["Addr [15:8]", 8]], [["Addr [7:0]", 8]]

Example:
```packet
{
  "title": "Simple Protocol Frame",
  "bitWidth": 8,
  "sections": [
    {"label": "Header\\n<2B>", "color": "transport", "rows": [
      [["Version", 4], ["Type", 4]],
      [["Length", 8]]
    ]},
    {"label": "Payload", "color": "payload", "rows": [
      [["Data (variable)", 8]]
    ]}
  ]
}
```''',
        'color': '#0ea5e9',
    },
    {
        'id': 'railroad_diagrams',
        'visibility': MODEL_DISCOVERABLE,
        'catalog_description': 'Render railroad (syntax) diagrams for grammars, regexes, and text formats',
        'name': 'Railroad Diagrams',
        'description': 'Generate railroad syntax diagrams from a JSON spec',
        'keywords': ['railroad', 'syntax', 'grammar', 'bnf', 'ebnf', 'regex',
                     'production', 'syntax-diagram', 'format'],
        'prompt': '''Render railroad (syntax) diagrams with a fenced ```railroad code block
containing a JSON spec. Use them wherever "what strings does this accept" is
the question: grammars, regex structure, URL/config/file formats, CLI syntax.

Top level — one production or a grammar of named productions:
  {"title": "...", "diagram": <node>}
  {"title": "...", "rules": [{"name": "expr", "diagram": <node>}, ...]}

Node vocabulary (each node is exactly ONE of):
- "literal"                          bare string = terminal (rounded box)
- {"terminal": "if"}                 literal token text
- {"nonterminal": "expression"}      reference to another production (square box)
- {"comment": "note"}                italic annotation on the line
- {"skip": true}                     empty path (rarely needed directly)
- {"sequence": [n1, n2, ...]}        items in order (a bare array also works)
- {"choice": [n1, n2, ...]}          alternatives; FIRST gets the straight line,
                                     so put the most common case first
- {"optional": n}                    bypass line above the item
- {"oneOrMore": n}                   loop back under the item (1+)
- {"oneOrMore": n, "separator": {"terminal": ","}}
                                     the return path shows the separator
- {"zeroOrMore": n}                  optional loop (accepts "separator" too)
- {"group": n, "label": "..."}       dashed box around a sub-expression

Example — a JSON-style number:
```railroad
{
  "title": "number",
  "diagram": {"sequence": [
    {"optional": {"terminal": "-"}},
    {"oneOrMore": {"nonterminal": "digit"}},
    {"optional": {"sequence": [
      {"terminal": "."},
      {"oneOrMore": {"nonterminal": "digit"}}
    ]}}
  ]}
}
```

Rules of thumb:
- Terminals are literal characters/tokens; nonterminals name other rules.
- Prefer several small named rules over one deeply nested diagram.
- JSON only — no functions or bare identifiers. Trailing commas and
  // comments are tolerated, but do not rely on that.''',
        'color': '#a855f7',
    },
    {
        'id': 'timing_diagrams',
        'visibility': MODEL_DISCOVERABLE,
        'catalog_description': 'Render digital timing diagrams (WaveDrom): clocks, buses, handshakes',
        'name': 'Timing Diagrams',
        'description': 'Generate WaveDrom digital timing diagrams from WaveJSON',
        'keywords': ['wavedrom', 'timing', 'waveform', 'clock', 'bus', 'signal',
                     'setup', 'hold', 'handshake', 'strobe', 'spi', 'i2c', 'uart'],
        'prompt': '''Render digital timing diagrams with a fenced ```wavedrom code block
containing WaveJSON. Use them for clock/data relationships, bus transactions,
handshakes, and setup/hold or latency questions.

Top level: { signal: [ <lane> | <group> | {} ], edge: [...], config: {...} }

A lane: { name: 'clk', wave: 'p......' } — one wave character per cycle:
- p / P   positive clock (capital = arrow on the edge); n / N negative clock
- 0 / 1   low / high level
- x       don't-care / undefined (hatched)
- z       high impedance
- = 2-9   data cycles (distinct fills); label them with data: ['A', 'B']
- .       extend the previous cycle
- |       gap marker (elided time)

Extras:
- Groups: ['bus', {name:'addr',...}, {name:'data',...}]; a bare {} is a spacer
- Timing arrows: mark lanes with node: '.a....b.' then edge: ['a~>b tRC']
  (~ curved, - straight; <, > arrowheads; trailing text is the label)
- period and phase per lane; config: { hscale: 2 } widens every cycle
- Title: { head: { text: 'SPI write', tick: 0 } }

Example — req/ack handshake with a latency annotation:
```wavedrom
{ signal: [
  { name: 'clk',  wave: 'p......' },
  { name: 'req',  wave: '01..0..', node: '.a.....' },
  { name: 'ack',  wave: '0..1.0.', node: '...b...' },
  { name: 'data', wave: 'x..=.x.', data: ['D0'] }
], edge: ['a~>b t_ack'] }
```

Rules of thumb:
- Every lane's wave string should be the SAME length — cycles align by index.
- Unquoted keys and single quotes are fine (WaveJSON is JSON5).
- A register bit-field layout ({reg: [...]}) renders too, but prefer the
  ```packet renderer for protocol frame layouts.''',
        'color': '#f59e0b',
    },
    {
        'id': 'flame_graphs',
        'visibility': MODEL_DISCOVERABLE,
        'catalog_description': 'Render interactive flame graphs from profiler output or a nested call tree',
        'name': 'Flame Graphs',
        'description': 'Visualize performance profiles as click-to-zoom flame graphs',
        'keywords': ['flamegraph', 'flame', 'profile', 'profiling', 'performance',
                     'py-spy', 'perf', 'cprofile', 'pprof', 'hotspot', 'slow',
                     'collapsed', 'stacks', 'latency'],
        # The fence marker is assembled from chr(96) rather than typed as a
        # literal triple backtick, matching the pgfplots skill below: a literal
        # one in this source terminates the enclosing markdown fence whenever
        # the file is quoted by tooling.
        'prompt': (
            'Render performance profiles with a ' + chr(96) * 3 + 'flamegraph\n'
            'fenced block. Frame width is time (or samples); clicking a frame\n'
            'zooms to it. Reach for this whenever the question is "why is this\n'
            'slow" or "where does the time go".\n'
            '\n'
            'TWO input forms -- prefer collapsed stacks when you have real\n'
            'profiler output.\n'
            '\n'
            '1. COLLAPSED STACKS, one line per unique call path:\n'
            '    main;handle_request;parse_json 120\n'
            '    main;handle_request;db_query 480\n'
            '    main;handle_request;db_query;tcp_wait 300\n'
            '    main;render 45\n'
            '   This is what py-spy record --format collapsed, perf script |\n'
            '   stackcollapse-perf.pl, and flamegraph.pl emit, so real\n'
            '   profiler output pastes in unchanged. Frame names may contain\n'
            '   spaces (parse (app.py:42)); only the trailing number is the\n'
            '   count. Lines starting with # are ignored.\n'
            '\n'
            '2. NESTED JSON, when you already hold a tree:\n'
            '    {"name": "main", "value": 645, "children": [\n'
            '      {"name": "handle_request", "value": 600, "children": [\n'
            '        {"name": "parse_json", "value": 120},\n'
            '        {"name": "db_query", "value": 480}\n'
            '      ]},\n'
            '      {"name": "render", "value": 45}\n'
            '    ]}\n'
            '   value is the INCLUSIVE total for that frame and everything\n'
            '   under it, so a parent is never smaller than the sum of its\n'
            '   children. The terse {n, v, c} spelling is also accepted.\n'
            '\n'
            'RULES OF THUMB\n'
            '- Prefer form 1. Emitting stack lines is more reliable than\n'
            '  summing a tree by hand, and a wrong parent total renders a\n'
            '  visibly broken chart.\n'
            '- Deepest frame last: outer;middle;inner count reads bottom-up\n'
            '  on screen.\n'
            '- Give real frame names from the profile. Invented names make the\n'
            '  chart a fiction, which is worse than a table of the numbers you\n'
            '  actually have.\n'
            '- Use a flame graph for a PROFILE (self/total time by call path).\n'
            '  For a request walkthrough use a sequence diagram; for latency\n'
            '  over time use a chart.'
        ),
        'color': '#ef4444',
    },
    {
        'id': 'pgfplots',
        'visibility': MODEL_DISCOVERABLE,
        'catalog_description': 'Render typeset function/data plots with pgfplots: math axes, log scales, 3D surfaces',
        'name': 'Typeset Plots (pgfplots)',
        'description': 'Generate publication-quality function and data plots with pgfplots',
        'keywords': ['pgfplots', 'plot', 'chart', 'axis', 'graph', 'function', 'curve',
                     'log', 'semilog', 'loglog', 'surface', '3d', 'colorbar',
                     'contour', 'errorbar', 'error bars', 'boxplot', 'histogram',
                     'queueing', 'latency', 'throughput', 'fit', 'regression'],
        # The fence marker is assembled from chr(96) rather than typed as a
        # literal triple backtick: a literal one in this source terminates the
        # enclosing markdown fence whenever the file is quoted by tooling.
        'prompt': (
            'Render typeset plots with a ' + chr(96) * 3 + 'pgfplots fenced\n'
            'block. Compiled by a local TeX install; the body is auto-wrapped\n'
            'in tikzpicture, so do NOT add \\documentclass, \\usepackage or\n'
            '\\begin{document} -- those are rejected.\n'
            '\n'
            'Prefer this over vega-lite/plotly when the LABELS are\n'
            'mathematical, when a fitted analytic curve sits alongside\n'
            'measured points, or when the plot should read continuously with\n'
            'KaTeX derivations elsewhere in the answer. Prefer vega-lite for\n'
            'interactive or faceted data exploration.\n'
            '\n'
            'Usually you write just the axis:\n'
            '    \\begin{axis}[xlabel={$t$}, ylabel={$v(t)$}, domain=0:10,\n'
            '                 samples=200]\n'
            '    \\addplot[thick, blue] {exp(-x)*sin(deg(x))};\n'
            '    \\addlegendentry{$e^{-t}\\sin t$}\n'
            '    \\end{axis}\n'
            '\n'
            'THE TRAP THAT PRODUCES WRONG OUTPUT SILENTLY\n'
            'pgfmath trig takes DEGREES, not radians. {sin(x)} over\n'
            'domain=0:6.28 compiles cleanly and draws an almost-straight\n'
            'line -- a plausible-looking, factually wrong plot, which is\n'
            'worse than an error. Convert with deg():\n'
            '    \\addplot[domain=0:6.28, samples=200] {sin(deg(x))};\n'
            '\n'
            'ALREADY IN THE PREAMBLE (do not re-declare)\n'
            '  compat    \\pgfplotsset{compat=newest} is already set\n'
            '  amsmath   \\dfrac \\text \\boldsymbol \\substack \\big* --\n'
            '            safe anywhere, including a legend entry (the\n'
            '            server reserves the row height; see LEGEND\n'
            '            ENTRIES below).\n'
            '  amssymb   \\mathbb \\mathfrak \\leqslant \\nleq\n'
            '  xcolor    svgnames + dvipsnames, so Crimson/Navy/Teal\n'
            '            resolve; blue!15 fractions work as usual\n'
            '  libraries fillbetween, statistics, polar, dateplot,\n'
            '            groupplots\n'
            '  siunitx   \\si \\SI \\qty -- loaded ONLY IF INSTALLED. If a\n'
            '            unit vanishes from a label, siunitx is absent on\n'
            '            this machine (tlmgr install siunitx); everything\n'
            '            above it is guaranteed.\n'
            '\n'
            'Any OTHER pgfplots library needs its own\n'
            '\\usepgfplotslibrary{...} as the first line of the body.\n'
            'mathtools is NOT loaded: \\coloneqq and\n'
            '\\DeclarePairedDelimiter are unavailable.\n'
            '\n'
            'LEGEND ENTRIES -- two traps that apply ONLY to legend text\n'
            '1. \\to is pgfplots OWN argument delimiter, so a \\to inside\n'
            '   \\addlegendentry{...} or legend entries={...} aborts the\n'
            '   compile with a misleading "\\def cs{...}" error naming\n'
            '   neither the legend nor \\to. The server rewrites it to\n'
            '   \\rightarrow and reports the fix -- the glyph is identical\n'
            '   (\\to is \\let to \\rightarrow) -- so either spelling works,\n'
            '   but \\rightarrow avoids the round trip.\n'
            '2. \\dfrac in a legend overflows its row: the default row\n'
            '   separation does not grow to fit a display-size fraction,\n'
            '   so it collides with the neighbouring entry. The server\n'
            '   adds legend style={row sep=6pt} and reports it, keeping\n'
            '   the fraction at the size you wrote -- so \\dfrac is fine\n'
            '   in a legend. If you set row sep YOURSELF it is respected\n'
            '   untouched: 2pt still overlaps, 4pt clears a simple\n'
            '   \\dfrac, 6pt clears a nested one.\n'
            'Both are fine in xlabel/ylabel/ticks/nodes.\n'
            '\n'
            'AXES\n'
            '  axis, semilogxaxis, semilogyaxis, loglogaxis, polaraxis\n'
            '  keys       width=, height=, xmin/xmax/ymin/ymax,\n'
            '             grid=both, legend pos=north west,\n'
            '             legend cell align={left}\n'
            '  categories symbolic x coords={alpha,beta} with xtick=data\n'
            '  dates      date coordinates in=x, xticklabel style={\n'
            '             rotate=45, anchor=east}\n'
            '\n'
            'PLOTS\n'
            '  function   \\addplot[domain=0:10, samples=200] {expr};\n'
            '  points     \\addplot coordinates {(0,1) (1,4) (2,9)};\n'
            '  table      \\pgfplotstableread{...}\\mytable then\n'
            '             \\addplot table[x=t, y=v] {\\mytable};\n'
            '  bars       ybar, or ybar stacked on the axis; bar width=\n'
            '  boxplot    \\addplot+[boxplot prepared={median=3,\n'
            '             upper quartile=4, ...}] coordinates {};\n'
            '  3D         \\addplot3[surf, shader=interp] {expr}; with\n'
            '             view={35}{30} and colorbar on the axis\n'
            '  error bars \\addplot[error bars/.cd, y dir=both, y explicit]\n'
            '               coordinates {(1,2) +- (0,0.3)};\n'
            '  band       name two bounding plots name path=hi and\n'
            '             name path=lo, then\n'
            '             \\addplot[blue!15] fill between[of=hi and lo];\n'
            '\n'
            'ANNOTATION -- anchor to DATA space, not the canvas\n'
            '  \\node[anchor=west] at (axis cs:0.8,16) {$\\rho=0.8$};\n'
            '  \\draw[gray, dashed] (axis cs:0.8,0) -- (axis cs:0.8,20);\n'
            'A bare at (0.8,16) is canvas coordinates: it renders happily,\n'
            'in the wrong place, and rescaling the axis moves it further\n'
            'off.\n'
            '\n'
            'RULES OF THUMB\n'
            '- Every \\addplot ends with a semicolon; omitting it gives a\n'
            '  confusing error pointing at a later line.\n'
            '- \\addlegendentry goes immediately AFTER its own \\addplot, or\n'
            '  set legend entries={a,b} once on the axis.\n'
            '- Helper/bounding plots you do not want in the legend need\n'
            '  forget plot.\n'
            '- For small multiples use the groupplots library, not several\n'
            '  fences.\n'
            '- Micro/degree/plus-minus signs typed literally in labels are\n'
            '  transliterated automatically and reported as an autofix, so\n'
            '  you may write them directly.'
        ),
        'color': '#0ea5e9',
    },
    {
        'id': 'statistical_charts',
        'visibility': MODEL_DISCOVERABLE,
        'catalog_description': 'Statistical analysis as Vega-Lite distribution charts: box, violin, ECDF, histogram, QQ, heatmap, error bars/CI',
        'name': 'Statistical Charts (Vega-Lite)',
        'description': 'Analyze a distribution and render it in Vega-Lite (figures you report come from analyze): box plots, violins, ECDFs, histograms, QQ plots, heatmaps, and error bars / confidence intervals',
        'keywords': ['distribution', 'spread', 'outlier', 'outliers', 'skew', 'skewed',
                     'quartile', 'percentile', 'iqr', 'box plot', 'boxplot', 'box-plot',
                     'violin', 'density', 'kde', 'ridgeline', 'ecdf', 'cdf',
                     'cumulative', 'histogram', 'qq', 'q-q', 'quantile', 'normality',
                     'is it normal', 'heatmap', 'heat map', 'correlation matrix',
                     'confidence interval', 'error bar', 'error bars', 'ci', 'stderr',
                     'standard error', 'variance', 'statistics', 'statistical'],
        # Every recipe below was verified by rendering it through the real
        # vega-lite pipeline (render_diagram).  The gotchas are the whole point:
        # each is a spec that renders a PLAUSIBLE-BUT-WRONG or empty chart when
        # the transform is done naively.  Fence markers are assembled from
        # chr(96) so a literal triple backtick in this source cannot terminate
        # the enclosing markdown fence when the file is quoted by tooling.
        'prompt': (
            'Render distribution and statistical shapes with a '
            + chr(96) * 3 + 'vega-lite fence. Vega-Lite has native marks for\n'
            'some of these and NONE for others -- the others are built from\n'
            'transforms, and doing them naively yields an empty or subtly wrong\n'
            'chart. Use these verified recipes.\n'
            '\n'
            'PREFER A DATASET HANDLE OVER INLINED NUMBERS. If the data is in a\n'
            'file or a prior tool result, register it (dataset_register) and set\n'
            '"data": {"url": "ziya://dataset/<id>"}, then let the TRANSFORMS\n'
            'below aggregate it. Do not hand-transcribe rows or pre-compute\n'
            'quartiles/means in your head -- that is exactly what these charts\n'
            'exist to avoid.\n'
            '\n'
            'A FIGURE YOU STATE IN PROSE (a median, a p95, a CI bound, a count of\n'
            'outliers) comes from analyze(sql=..., inputs={alias: dataset id or\n'
            'path}) over the same dataset, not from reading it off the chart. The\n'
            'chart shows the shape; analyze gives the number.\n'
            '\n'
            'WHICH SHAPE FOR WHICH QUESTION\n'
            '- one group, "the shape / is it skewed / modes" -> histogram or density\n'
            '- compare a few groups spread / medians / outliers -> box plot\n'
            '- compare many groups full shape (bi-modality shows) -> violin / ridgeline\n'
            '- "what fraction is below X / compare distributions exactly" -> ECDF\n'
            '- "is it normal / does it match distribution D" -> QQ plot\n'
            '- matrix of values, or 2-variable density / correlation -> heatmap\n'
            '- a mean/estimate with its uncertainty -> error bars (CI)\n'
            '\n'
            'BOX PLOT -- native mark. State the whisker rule; the default is\n'
            'Tukey (1.5*IQR), which HIDES points beyond the whiskers as\n'
            'outliers. Use extent "min-max" if you do not want outlier trimming.\n'
            + chr(96) * 3 + 'vega-lite\n'
            '{"data": {"url": "ziya://dataset/ds_x"},\n'
            ' "mark": {"type": "boxplot", "extent": "min-max"},\n'
            ' "encoding": {"x": {"field": "group", "type": "nominal"},\n'
            '              "y": {"field": "value", "type": "quantitative"}}}\n'
            + chr(96) * 3 + '\n'
            '\n'
            'HISTOGRAM -- bin the FIELD, count the rows. bin.step for\n'
            'fixed-width bins, bin.maxbins otherwise. Do not pre-group yourself.\n'
            + chr(96) * 3 + 'vega-lite\n'
            '{"data": {"url": "ziya://dataset/ds_x"}, "mark": "bar",\n'
            ' "encoding": {"x": {"field": "value", "bin": {"maxbins": 30}, "type": "quantitative"},\n'
            '              "y": {"aggregate": "count", "type": "quantitative"}}}\n'
            + chr(96) * 3 + '\n'
            '\n'
            'VIOLIN / RIDGELINE -- there is NO violin mark. Use the density\n'
            'transform -> area, stacked center, axis hidden, one small multiple\n'
            'per group. Set extent to the data range or the tails clip. row =\n'
            'ridgeline (stacked), column = side-by-side violins.\n'
            + chr(96) * 3 + 'vega-lite\n'
            '{"data": {"url": "ziya://dataset/ds_x"},\n'
            ' "transform": [{"density": "value", "groupby": ["group"], "extent": [0, 100]}],\n'
            ' "mark": "area",\n'
            ' "encoding": {"x": {"field": "value", "type": "quantitative"},\n'
            '              "y": {"field": "density", "type": "quantitative", "stack": "center", "axis": null},\n'
            '              "row": {"field": "group", "type": "nominal"},\n'
            '              "color": {"field": "group", "type": "nominal", "legend": null}}}\n'
            + chr(96) * 3 + '\n'
            '\n'
            'ECDF -- there is NO ecdf transform. Sort within group, running\n'
            'count, divide by group total, step interpolation. Exact (no\n'
            'smoothing), so it is the honest way to compare two distributions.\n'
            + chr(96) * 3 + 'vega-lite\n'
            '{"data": {"url": "ziya://dataset/ds_x"},\n'
            ' "transform": [\n'
            '   {"sort": [{"field": "value"}], "window": [{"op": "count", "as": "cnt"}], "groupby": ["group"]},\n'
            '   {"joinaggregate": [{"op": "count", "field": "value", "as": "total"}], "groupby": ["group"]},\n'
            '   {"calculate": "datum.cnt/datum.total", "as": "ecdf"}],\n'
            ' "mark": {"type": "line", "interpolate": "step-after"},\n'
            ' "encoding": {"x": {"field": "value", "type": "quantitative"},\n'
            '              "y": {"field": "ecdf", "type": "quantitative", "title": "cumulative"},\n'
            '              "color": {"field": "group", "type": "nominal"}}}\n'
            + chr(96) * 3 + '\n'
            '\n'
            'QQ PLOT (vs normal) -- the quantile transform emits (p, v); map p\n'
            'through the inverse-normal CDF quantileNormal(datum.p) for the\n'
            'theoretical axis. Straight line == matches normal; curved tails ==\n'
            'heavy/light tails.\n'
            + chr(96) * 3 + 'vega-lite\n'
            '{"data": {"url": "ziya://dataset/ds_x"},\n'
            ' "transform": [{"quantile": "value", "step": 0.02, "as": ["p", "v"]},\n'
            '               {"calculate": "quantileNormal(datum.p)", "as": "norm"}],\n'
            ' "mark": "point",\n'
            ' "encoding": {"x": {"field": "norm", "type": "quantitative", "title": "theoretical quantile"},\n'
            '              "y": {"field": "v", "type": "quantitative", "title": "sample quantile"}}}\n'
            + chr(96) * 3 + '\n'
            '\n'
            'HEATMAP -- rect + quantitative color. Use a perceptually uniform\n'
            'scheme (viridis/magma), NOT the default. For a 2-D histogram /\n'
            'density, bin both axes and aggregate:"count" the color. For a\n'
            'correlation matrix, feed already-computed r values as (x, y, r)\n'
            'rows with a diverging scheme centered at 0 -- use a Vega scheme\n'
            'NAME: one of redblue, blueorange, redyellowblue, purpleorange,\n'
            'spectral (NOT RdBu / coolwarm / RdYlBu -- those are not Vega\n'
            'scheme names and are silently dropped to the default), plus\n'
            '"domainMid": 0 on the scale so 0 sits at the neutral midpoint.\n'
            + chr(96) * 3 + 'vega-lite\n'
            '{"data": {"url": "ziya://dataset/ds_x"}, "mark": "rect",\n'
            ' "encoding": {"x": {"field": "col", "type": "ordinal"},\n'
            '              "y": {"field": "row", "type": "ordinal"},\n'
            '              "color": {"field": "v", "type": "quantitative", "scale": {"scheme": "viridis"}}}}\n'
            + chr(96) * 3 + '\n'
            '\n'
            'ERROR BARS / CONFIDENCE INTERVALS -- the errorbar mark computes the\n'
            'interval from the RAW rows; feed it UN-aggregated data and pick\n'
            'extent ("ci" = bootstrapped 95%, "stderr", "stdev", or "iqr").\n'
            'Layer a point whose y is aggregate:"mean" for the center dot. Do\n'
            'NOT pre-average the data then hand it to errorbar -- it needs the\n'
            'spread to compute the interval.\n'
            + chr(96) * 3 + 'vega-lite\n'
            '{"data": {"url": "ziya://dataset/ds_x"},\n'
            ' "encoding": {"x": {"field": "group", "type": "nominal"}},\n'
            ' "layer": [\n'
            '   {"mark": {"type": "errorbar", "extent": "ci"},\n'
            '    "encoding": {"y": {"field": "value", "type": "quantitative", "title": "value"}}},\n'
            '   {"mark": {"type": "point", "filled": true, "size": 60},\n'
            '    "encoding": {"y": {"aggregate": "mean", "field": "value", "type": "quantitative"}}}]}\n'
            + chr(96) * 3 + '\n'
            '\n'
            'CROSS-CUTTING\n'
            '- vega_type matters: a numeric column encoded as "nominal" becomes\n'
            '  categorical axis ticks and breaks binning/aggregation. Trust\n'
            '  dataset_describe vega_type.\n'
            '- For small multiples of any of the above, add "column" or "row"\n'
            '  rather than emitting several fences.\n'
            '- When the labels are mathematical or a fitted analytic curve sits\n'
            '  alongside the points, prefer the pgfplots skill instead.'
        ),
        'color': '#22c55e',
    },
    {
        'id': 'plotly_charts',
        'visibility': MODEL_DISCOVERABLE,
        'catalog_description': 'Plotly recipes for flows, hierarchies and KPIs: sankey, treemap/sunburst, funnel, waterfall, indicator/gauge, parallel coordinates',
        'name': 'Flow, Hierarchy & KPI Charts (Plotly)',
        'description': 'Render flow, hierarchy and specialty charts in Plotly: sankey, treemap, sunburst, funnel, waterfall, indicator gauges and parallel coordinates',
        'keywords': ['sankey', 'flow', 'flows', 'throughput', 'where does it go', 'traffic mix',
                     'budget flow', 'energy flow', 'treemap', 'sunburst', 'icicle', 'hierarchy',
                     'breakdown', 'composition', 'disk usage', 'share of', 'part of whole',
                     'funnel', 'conversion', 'pipeline stages', 'drop-off', 'cohort',
                     'waterfall', 'bridge', 'running total', 'variance', 'what changed',
                     'kpi', 'gauge', 'indicator', 'single number', 'delta', 'sla',
                     'parallel coordinates', 'parcoords', 'trade-off', 'multi-dimensional',
                     'plotly'],
        # Every recipe below was verified by rendering it through the real
        # plotly pipeline (render_diagram).  The gotchas are index/array
        # alignment mistakes that render a plausible-but-wrong chart, not an
        # error.  Fence markers are assembled from chr(96) so a literal triple
        # backtick in this source cannot terminate an enclosing markdown fence.
        'prompt': (
            'Render flow, hierarchy and KPI charts with a ' + chr(96) * 3
            + 'plotly fence containing {"data": [...], "layout": {...}}. These\n'
            'shapes have no vega-lite equivalent; reach for plotly here, and\n'
            'for vega-lite when the question is a distribution or a time series.\n'
            '\n'
            'WHICH SHAPE FOR WHICH QUESTION\n'
            '- "where does X go / how does it split / traffic or budget mix" -> sankey\n'
            '- "what makes up the whole / breakdown by nested category" -> treemap (or sunburst if depth matters more than area)\n'
            '- "how many survive each stage / conversion / drop-off" -> funnel\n'
            '- "how did we get from A to B / what changed / bridge" -> waterfall\n'
            '- "one number vs target / SLA / is it green" -> indicator (gauge + delta)\n'
            '- "trade-offs across 4+ dimensions per item" -> parcoords\n'
            'For anything on a MAP (sites, PoPs, per-country values, routes)\n'
            'load the geo_maps skill: scattergeo / choropleth render offline.\n'
            'Do NOT use the mapbox trace family: it needs a tile server.\n'
            '\n'
            'SANKEY -- nodes are ONE label array; links are THREE parallel\n'
            'arrays indexed into it. A link is (source[i], target[i], value[i]).\n'
            'The index gotcha: source/target are 0-based positions in\n'
            'node.label, not names. Off-by-one draws a plausible chart with the\n'
            'wrong flow. Keep node.label deduplicated; a repeated label is a\n'
            'second node, not the same one.\n'
            + chr(96) * 3 + 'plotly\n'
            '{"data": [{"type": "sankey",\n'
            '  "node": {"label": ["Ingress", "Cache", "Origin", "Client"], "pad": 15},\n'
            '  "link": {"source": [0, 0, 1, 2],\n'
            '           "target": [1, 2, 3, 3],\n'
            '           "value":  [70, 30, 70, 30]}}],\n'
            ' "layout": {"title": {"text": "Request flow (req/s)"}}}\n'
            + chr(96) * 3 + '\n'
            '\n'
            'TREEMAP / SUNBURST -- flat arrays: labels, parents, values. The\n'
            'root has parents "". Every parents[i] must EXACTLY match some\n'
            'labels[j] (case, whitespace); a mismatch silently orphans the\n'
            'subtree and it vanishes. Duplicate labels under different parents\n'
            'need unique ids: add "ids" and point "parents" at ids instead.\n'
            'Use branchvalues "total" when parent values are the sum of their\n'
            'children (e.g. disk usage); omit it when only leaves carry values.\n'
            + chr(96) * 3 + 'plotly\n'
            '{"data": [{"type": "treemap",\n'
            '  "labels":  ["/", "var", "usr", "log", "cache", "lib", "bin"],\n'
            '  "parents": ["", "/", "/", "var", "var", "usr", "usr"],\n'
            '  "values":  [100, 60, 40, 45, 15, 30, 10],\n'
            '  "branchvalues": "total"}],\n'
            ' "layout": {"title": {"text": "Disk usage (GB)"}}}\n'
            + chr(96) * 3 + '\n'
            'Swap "type": "sunburst" for the same arrays as concentric rings.\n'
            '\n'
            'FUNNEL -- y is the stage name, x the count; order y top-to-bottom\n'
            'as the user experiences it. textinfo "value+percent initial" shows\n'
            'survival vs the first stage; "percent previous" shows per-step\n'
            'drop-off. Values should be monotonically non-increasing; if they\n'
            'are not, it is not a funnel -- use a bar chart.\n'
            + chr(96) * 3 + 'plotly\n'
            '{"data": [{"type": "funnel",\n'
            '  "y": ["Visited", "Signed up", "Activated", "Paid"],\n'
            '  "x": [12000, 4800, 2100, 640],\n'
            '  "textinfo": "value+percent initial"}],\n'
            ' "layout": {"title": {"text": "Conversion funnel"}}}\n'
            + chr(96) * 3 + '\n'
            '\n'
            'WATERFALL -- "measure" is a parallel array of "relative" (a delta\n'
            'bar floating from the running total), "total" (a bar from zero\n'
            'showing the running total), or "absolute" (reset to a value).\n'
            'The gotcha: a missing or misaligned measure entry defaults to\n'
            'relative, so a final "Total" row becomes a delta and the chart\n'
            'lies. Negative deltas are negative numbers in y, not a separate\n'
            'trace.\n'
            + chr(96) * 3 + 'plotly\n'
            '{"data": [{"type": "waterfall",\n'
            '  "x": ["Q1 start", "New", "Churn", "Upsell", "Q1 end"],\n'
            '  "y": [400, 120, -60, 35, 0],\n'
            '  "measure": ["absolute", "relative", "relative", "relative", "total"],\n'
            '  "connector": {"line": {"color": "gray"}}}],\n'
            ' "layout": {"title": {"text": "ARR bridge ($k)"}}}\n'
            + chr(96) * 3 + '\n'
            'The "total" row y is ignored (computed); put 0 or omit it.\n'
            '\n'
            'INDICATOR -- one number, optionally a gauge and a delta vs a\n'
            'reference. mode is any combination of "number", "delta", "gauge".\n'
            'Give the trace its own title; the renderer keeps it clear of the\n'
            'layout title. For several KPIs, use several indicator traces with\n'
            'domain {"row": r, "column": c} and layout.grid {"rows", "columns"}.\n'
            + chr(96) * 3 + 'plotly\n'
            '{"data": [{"type": "indicator", "mode": "number+gauge+delta",\n'
            '  "value": 99.72, "number": {"suffix": "%"},\n'
            '  "delta": {"reference": 99.9, "suffix": "%"},\n'
            '  "gauge": {"axis": {"range": [99, 100]},\n'
            '            "threshold": {"value": 99.9, "line": {"color": "red", "width": 3}}},\n'
            '  "title": {"text": "Availability"}}],\n'
            ' "layout": {"title": {"text": "SLA this month"}}}\n'
            + chr(96) * 3 + '\n'
            'Set gauge.axis.range tightly around the meaningful band (99-100\n'
            'here); 0-100 flattens every SLA to a full dial.\n'
            '\n'
            'PARALLEL COORDINATES -- one trace, dimensions[] each with label\n'
            'and a values array; the k-th entry of every dimension is the same\n'
            'item. All values arrays MUST be the same length or lines drop\n'
            'silently. Colour the lines by one dimension via line.color +\n'
            'colorscale so the trade-off reads.\n'
            + chr(96) * 3 + 'plotly\n'
            '{"data": [{"type": "parcoords",\n'
            '  "line": {"color": [12, 35, 60, 90], "colorscale": "Viridis"},\n'
            '  "dimensions": [\n'
            '    {"label": "Cost ($/h)", "values": [0.10, 0.25, 0.48, 0.96]},\n'
            '    {"label": "vCPU",      "values": [2, 4, 8, 16]},\n'
            '    {"label": "RAM (GB)",  "values": [4, 16, 32, 64]},\n'
            '    {"label": "p99 (ms)",  "values": [120, 80, 45, 30]}]}],\n'
            ' "layout": {"title": {"text": "Instance trade-offs"}}}\n'
            + chr(96) * 3 + '\n'
            '\n'
            'CROSS-CUTTING\n'
            '- Every array in a trace is parallel: label[i] / parents[i] /\n'
            '  measure[i] / values[i] describe the SAME item. Count them before\n'
            '  emitting; a length mismatch is the most common silent failure.\n'
            '- Do not set layout.width/height or paper/plot background; the\n'
            '  renderer sizes and themes the chart for the current surface.\n'
            '- Colours: hex, or a named colorscale. plotly.js itself knows 18\n'
            '  names, spelled exactly: Blackbody, Bluered, Blues, Cividis,\n'
            '  Earth, Electric, Greens, Greys, Hot, Jet, Picnic, Portland, Rainbow,\n'
            '  RdBu, Reds, Viridis, YlGnBu, YlOrRd.\n'
            '  plotly.py names (Plasma, Inferno, Magma, Turbo, Spectral, RdYlGn,\n'
            '  ...) and a "_r" suffix are translated by the renderer. Any other\n'
            '  name is ignored without an error and the default scale is drawn.\n'
            '- Subplots that share an axis: set "matches" on the follower\n'
            '  (layout.xaxis2 = {"matches": "x"}). shared_xaxes / shared_yaxes\n'
            '  are plotly.py make_subplots arguments, not layout.grid keys.\n'
            '- One chart per fence. For a KPI panel use indicator domains, not\n'
            '  several fences.'
        ),
        'color': '#f97316',
    },
    {
        'id': 'spatial_charts',
        'visibility': MODEL_DISCOVERABLE,
        'catalog_description': 'Plotly recipes for 3D and spatial figures: surface/loss landscapes, 3D scatter, topographic contours, meshes, vector fields, animated dynamics with Play/slider',
        'name': '3D, Spatial & Dynamics Charts (Plotly)',
        'description': 'Render interactive 3D surfaces, 3D scatter, topographic contour maps, meshes, vector fields and time-animated figures in Plotly',
        'keywords': ['3d', 'surface', 'landscape', 'loss landscape', 'terrain', 'elevation',
                     'topographic', 'topography', 'contour', 'contour map', 'heightmap',
                     'scatter3d', 'point cloud', 'embedding', 'pca', 't-sne', 'umap',
                     'mesh', 'mesh3d', 'vector field', 'flow field', 'cone', 'streamtube',
                     'phase portrait', 'phase space', 'trajectory', 'dynamics', 'animate',
                     'animation', 'over time', 'time slider', 'play button', 'frames',
                     'rotate', 'interactive 3d', 'plotly'],
        # Every recipe below was verified through the headless render pipeline
        # (tests/test_spatial_charts_skill_recipes_e2e.py re-checks them): the
        # WebGL families produce a canvas, not the grey "WebGL is not supported"
        # panel, and the frames recipe registers its frames so Play/slider work.
        # Fences are assembled from chr(96) so a literal triple backtick in this
        # source cannot terminate an enclosing markdown fence. Recipes are
        # strict JSON on purpose: the test parses them with json.loads.
        'prompt': (
            'Render 3D, spatial and animated figures with a ' + chr(96) * 3
            + 'plotly fence containing {"data": [...], "layout": {...}} (plus\n'
            '"frames": [...] for animation). These render interactively: the\n'
            'user can rotate a 3D scene, hover a point, and scrub a slider, so\n'
            'prefer them to a static pgfplots surface unless the labels are\n'
            'mathematical typesetting.\n'
            '\n'
            'WHICH SHAPE FOR WHICH QUESTION\n'
            '- "loss landscape / response surface / z = f(x,y)" -> surface (+ projected contours)\n'
            '- "terrain / elevation / topographic map / heightmap in 2D" -> contour, coloring "heatmap"\n'
            '- "embedding / point cloud / 3 numeric dims per item" -> scatter3d\n'
            '- "a solid / a shape / a hull from vertices" -> mesh3d\n'
            '- "vector field / flow direction at points" -> cone (3D). No 2D quiver trace exists;\n'
            '  for 2D use a vega-lite layer of rule + point instead.\n'
            '- "how it evolves / trajectory over time / phase portrait" -> frames + slider + Play\n'
            'For anything on a MAP of the Earth (sites, PoPs, per-country values,\n'
            'routes) load the geo_maps skill: scattergeo / choropleth render offline.\n'
            'Do NOT use the mapbox trace family: it needs a tile server.\n'
            '\n'
            'SURFACE -- z is a 2D array (rows = y, cols = x). x/y are optional\n'
            '1D arrays of the same lengths; omit them for index axes. The gotcha:\n'
            'a ragged or 1D z renders an empty scene with no error. Projected\n'
            'contours (contours.z.project.z) put a topo map on the floor so the\n'
            'minimum is readable from any camera angle.\n'
            + chr(96) * 3 + 'plotly\n'
            '{"data": [{"type": "surface",\n'
            '  "z": [[1, 2, 3, 2, 1], [2, 4, 6, 4, 2], [3, 6, 9, 6, 3], [2, 4, 6, 4, 2], [1, 2, 3, 2, 1]],\n'
            '  "colorscale": "Viridis",\n'
            '  "contours": {"z": {"show": true, "usecolormap": true, "project": {"z": true}}}}],\n'
            ' "layout": {"title": {"text": "Loss landscape"},\n'
            '  "scene": {"xaxis": {"title": {"text": "w1"}}, "yaxis": {"title": {"text": "w2"}}, "zaxis": {"title": {"text": "loss"}}}}}\n'
            + chr(96) * 3 + '\n'
            'Axis titles live under layout.scene.{x,y,z}axis, NOT layout.xaxis;\n'
            'the 2D keys are silently ignored for a 3D scene.\n'
            '\n'
            'CONTOUR AS TOPOGRAPHY -- same z grid as surface, drawn flat.\n'
            'contours.coloring "heatmap" fills between lines; showlabels prints\n'
            'the level on each line like a paper map. yaxis.scaleanchor "x"\n'
            'keeps ground distance isotropic so slopes are not distorted.\n'
            + chr(96) * 3 + 'plotly\n'
            '{"data": [{"type": "contour",\n'
            '  "z": [[10, 10.6, 12.5, 15.1, 20.2], [10.4, 11.3, 13.8, 17.5, 22.8], [11.2, 12.9, 16.2, 20.9, 26.1], [12.4, 14.9, 19.4, 25.3, 30.4], [14.0, 17.4, 23.4, 30.1, 35.0]],\n'
            '  "x": [-2, -1, 0, 1, 2], "y": [-2, -1, 0, 1, 2],\n'
            '  "colorscale": "Earth",\n'
            '  "contours": {"coloring": "heatmap", "showlabels": true, "labelfont": {"size": 10}},\n'
            '  "line": {"width": 1}}],\n'
            ' "layout": {"title": {"text": "Elevation (m)"}, "xaxis": {"title": {"text": "east"}}, "yaxis": {"title": {"text": "north"}, "scaleanchor": "x"}}}\n'
            + chr(96) * 3 + '\n'
            '\n'
            'SCATTER3D -- x, y, z are parallel arrays; the k-th entry of each is\n'
            'the same item. Put the label in "text" so hover names the point.\n'
            'Colour by a fourth variable via marker.color (an array) + colorscale;\n'
            'a colorbar title says what it encodes. Keep marker.size <= 8; plotly\n'
            'does not thin overlapping 3D markers.\n'
            + chr(96) * 3 + 'plotly\n'
            '{"data": [{"type": "scatter3d", "mode": "markers",\n'
            '  "x": [1, 2, 3, 4, 5, 6], "y": [2, 1, 4, 3, 6, 5], "z": [5, 6, 2, 4, 1, 3],\n'
            '  "text": ["a", "b", "c", "d", "e", "f"],\n'
            '  "marker": {"size": 6, "color": [5, 6, 2, 4, 1, 3], "colorscale": "Viridis", "colorbar": {"title": {"text": "z"}}}}],\n'
            ' "layout": {"title": {"text": "Embedding (PCA-3)"},\n'
            '  "scene": {"xaxis": {"title": {"text": "PC1"}}, "yaxis": {"title": {"text": "PC2"}}, "zaxis": {"title": {"text": "PC3"}}}}}\n'
            + chr(96) * 3 + '\n'
            'For a 3D line/trajectory use mode "lines" on the same trace.\n'
            '\n'
            'MESH3D -- x/y/z are the vertices; i/j/k are three parallel arrays\n'
            'of vertex INDICES, one triangle per position. The gotcha: an index\n'
            '>= vertex count drops the whole mesh silently. Omit i/j/k and set\n'
            'alphahull 0 to let plotly build the convex hull.\n'
            + chr(96) * 3 + 'plotly\n'
            '{"data": [{"type": "mesh3d",\n'
            '  "x": [0, 1, 1, 0, 0.5], "y": [0, 0, 1, 1, 0.5], "z": [0, 0, 0, 0, 1],\n'
            '  "i": [0, 0, 0, 0, 0, 1], "j": [1, 2, 1, 2, 3, 2], "k": [2, 3, 4, 4, 4, 4],\n'
            '  "opacity": 0.8, "intensity": [0, 0, 0, 0, 1], "colorscale": "Portland"}],\n'
            ' "layout": {"title": {"text": "Pyramid mesh"}}}\n'
            + chr(96) * 3 + '\n'
            '\n'
            'CONE (vector field) -- x/y/z anchor each arrow, u/v/w are its\n'
            'components. sizemode "absolute" + sizeref keeps arrows comparable\n'
            'across the field; the default scales by the largest vector.\n'
            + chr(96) * 3 + 'plotly\n'
            '{"data": [{"type": "cone",\n'
            '  "x": [0, 0, 0, 1, 1, 1], "y": [0, 1, 2, 0, 1, 2], "z": [0, 0, 0, 0, 0, 0],\n'
            '  "u": [1, 1, 1, 0, 0, 0], "v": [0, 0, 0, 1, 1, 1], "w": [0.2, 0.4, 0.6, 0.2, 0.4, 0.6],\n'
            '  "sizemode": "absolute", "sizeref": 0.5, "colorscale": "Blues"}],\n'
            ' "layout": {"title": {"text": "Flow field"}}}\n'
            + chr(96) * 3 + '\n'
            '\n'
            'ANIMATION (frames) -- "data" is frame 0 drawn at load; "frames" is\n'
            'a top-level array of {"name", "data", "layout"} deltas, one per time\n'
            'step. The Play button is layout.updatemenus with method "animate"\n'
            'and args [null, ...]; the slider is layout.sliders whose steps call\n'
            'method "animate" with [["<frame name>"], ...]. The gotcha: frame\n'
            'names are STRINGS and every slider step must name an existing\n'
            'frame, or the slider moves and nothing changes. Fix axis ranges in\n'
            'layout so the view does not jump between frames. Put "frames" at\n'
            'the spec root, never inside layout.\n'
            + chr(96) * 3 + 'plotly\n'
            '{"data": [{"type": "scatter", "mode": "lines+markers", "x": [0], "y": [0], "name": "trajectory"}],\n'
            ' "layout": {"title": {"text": "Phase portrait, t = 0"},\n'
            '  "xaxis": {"range": [-1.5, 1.5], "title": {"text": "x"}},\n'
            '  "yaxis": {"range": [-1.5, 1.5], "title": {"text": "v"}},\n'
            '  "updatemenus": [{"type": "buttons", "showactive": false, "x": 0, "y": -0.15, "xanchor": "left",\n'
            '    "buttons": [{"label": "Play", "method": "animate",\n'
            '                 "args": [null, {"frame": {"duration": 300}, "fromcurrent": true, "transition": {"duration": 0}}]},\n'
            '                {"label": "Pause", "method": "animate",\n'
            '                 "args": [[null], {"mode": "immediate", "frame": {"duration": 0}}]}]}],\n'
            '  "sliders": [{"x": 0.15, "len": 0.85, "y": -0.15, "currentvalue": {"prefix": "t = "},\n'
            '    "steps": [{"label": "0", "method": "animate", "args": [["0"], {"mode": "immediate", "frame": {"duration": 0}}]},\n'
            '              {"label": "1", "method": "animate", "args": [["1"], {"mode": "immediate", "frame": {"duration": 0}}]},\n'
            '              {"label": "2", "method": "animate", "args": [["2"], {"mode": "immediate", "frame": {"duration": 0}}]}]}]},\n'
            ' "frames": [\n'
            '  {"name": "0", "data": [{"x": [1.0], "y": [0.0]}], "layout": {"title": {"text": "Phase portrait, t = 0"}}},\n'
            '  {"name": "1", "data": [{"x": [1.0, 0.54], "y": [0.0, -0.84]}], "layout": {"title": {"text": "Phase portrait, t = 1"}}},\n'
            '  {"name": "2", "data": [{"x": [1.0, 0.54, -0.42], "y": [0.0, -0.84, -0.91]}], "layout": {"title": {"text": "Phase portrait, t = 2"}}}]}\n'
            + chr(96) * 3 + '\n'
            'A growing trajectory (as above) appends to x/y each frame; a moving\n'
            'particle replaces them. Keep frame count <= ~60; frames are stored\n'
            'in the page, not streamed.\n'
            '\n'
            'CROSS-CUTTING\n'
            '- All arrays in a trace are parallel (x[i], y[i], z[i], text[i],\n'
            '  marker.color[i] are one item). Count them before emitting.\n'
            '- colorscale: plotly.js itself knows 18 names, spelled exactly:\n'
            '  Blackbody, Bluered, Blues, Cividis,\n'
            '  Earth, Electric, Greens, Greys, Hot, Jet, Picnic, Portland, Rainbow,\n'
            '  RdBu, Reds, Viridis, YlGnBu, YlOrRd.\n'
            '  plotly.py names (Plasma, Inferno, Magma, Turbo, ...) and a "_r"\n'
            '  suffix are translated by the renderer. Any other name is ignored\n'
            '  without an error and the default scale is drawn.\n'
            '- Do not set layout.width/height or paper/plot background; the\n'
            '  renderer sizes and themes the chart for the current surface.\n'
            '- One scene per fence. For side-by-side 3D views use scene/scene2\n'
            '  with domain.x splits, not two fences.\n'
            '- Grids larger than ~200x200 for surface/contour, or >50k points for\n'
            '  scatter3d, get slow to rotate; downsample first.'
        ),
        'color': '#8b5cf6',
    },
    {
        'id': 'geo_maps',
        'visibility': MODEL_DISCOVERABLE,
        'catalog_description': 'Plotly geo recipes for maps: sites/PoPs as points, great-circle latency or traffic arcs between them, per-country / per-state choropleths, flat projections or a draggable orthographic globe; basemaps ship with Ziya so nothing is fetched',
        'name': 'Maps: Sites, Routes & Choropleths (Plotly geo)',
        'description': 'Render geographic maps: points at lat/lon, great-circle arcs coloured by a metric, choropleths by country or US state, on a flat map or a globe',
        'keywords': ['map', 'maps', 'geographic', 'geography', 'geo', 'world map', 'globe',
                     'latitude', 'longitude', 'lat/lon', 'coordinates', 'pop', 'pops',
                     'points of presence', 'sites', 'data centers', 'data centres', 'regions',
                     'edge locations', 'gateways', 'ground stations', 'great circle', 'arcs',
                     'routes', 'latency between', 'traffic between', 'choropleth', 'country',
                     'countries', 'states', 'per-country', 'per-region', 'by country',
                     'scattergeo', 'orthographic', 'projection', 'plotly'],
        # The basemap outlines are served from /static/topojson/ (see
        # frontend/scripts/fetch-topojson.sh and plotlyPlugin.ts
        # PLOTLY_TOPOJSON_URL), so these recipes need no network.  Every recipe
        # is strict JSON: tests/test_geo_maps_skill.py parses them and
        # tests/test_geo_maps_skill_recipes_e2e.py renders them and checks the
        # topojson actually loaded.  Fences are assembled from chr(96).
        'prompt': (
            'Render maps with a ' + chr(96) * 3 + 'plotly fence containing\n'
            '{"data": [...], "layout": {"geo": {...}}}. Two trace types cover it:\n'
            '- scattergeo: anything at a lat/lon -- sites, PoPs, gateways, cities,\n'
            '  and the LINES between them (drawn as great circles automatically).\n'
            '- choropleth: one value per country (locationmode "ISO-3") or per US\n'
            '  state (locationmode "USA-states" with scope "usa").\n'
            'Do NOT use scattermapbox / choroplethmapbox / densitymapbox or the\n'
            '"scattermap"/"choroplethmap" family: they need a tile server and the\n'
            'security policy blocks it. The two types above render offline.\n'
            '\n'
            'SITES + LATENCY ARCS -- one markers trace for the sites, then ONE\n'
            'lines trace PER LATENCY BAND so the legend doubles as the colour\n'
            'key. Inside a lines trace, consecutive (lat[i], lon[i]) pairs are\n'
            'joined; a null in BOTH lat and lon breaks the line, so several\n'
            'links fit in one trace. Each link is two points plus a null.\n'
            + chr(96) * 3 + 'plotly\n'
            '{"data": [\n'
            '  {"type": "scattergeo", "name": "PoP", "mode": "markers+text",\n'
            '   "lat": [47.61, 37.37, 40.71, 51.51, 1.35],\n'
            '   "lon": [-122.33, -122.04, -74.01, -0.13, 103.82],\n'
            '   "text": ["SEA", "SJC", "JFK", "LHR", "SIN"], "textposition": "top center",\n'
            '   "marker": {"size": 9, "color": "#1f77b4"},\n'
            '   "hovertemplate": "%{text}<br>%{lat:.2f}, %{lon:.2f}<extra></extra>"},\n'
            '  {"type": "scattergeo", "name": "< 40 ms", "mode": "lines",\n'
            '   "lat": [47.61, 37.37, null, 37.37, 40.71], "lon": [-122.33, -122.04, null, -122.04, -74.01],\n'
            '   "line": {"width": 2, "color": "#2ca02c"}, "hoverinfo": "name"},\n'
            '  {"type": "scattergeo", "name": "40-100 ms", "mode": "lines",\n'
            '   "lat": [40.71, 51.51], "lon": [-74.01, -0.13],\n'
            '   "line": {"width": 2, "color": "#ff7f0e"}, "hoverinfo": "name"},\n'
            '  {"type": "scattergeo", "name": "> 100 ms", "mode": "lines",\n'
            '   "lat": [37.37, 1.35], "lon": [-122.04, 103.82],\n'
            '   "line": {"width": 2, "color": "#d62728"}, "hoverinfo": "name"}],\n'
            ' "layout": {"title": {"text": "PoP mesh, p50 latency"},\n'
            '  "geo": {"projection": {"type": "natural earth"}, "showland": true,\n'
            '          "showcountries": true, "fitbounds": "locations"}}}\n'
            + chr(96) * 3 + '\n'
            'To show each link\'s own value on hover, emit one lines trace per\n'
            'link with "hovertemplate": "SEA-SJC: 18 ms<extra></extra>" and\n'
            '"showlegend": false, and keep the banded traces only for the legend.\n'
            'Scale "marker.size" by traffic (an array, same length as lat) when\n'
            'the sites carry a magnitude; keep sizes in 5-30 px.\n'
            '\n'
            'GLOBE -- an orthographic projection is a draggable globe. "rotation"\n'
            'picks the hemisphere that faces the viewer; centre it on the data.\n'
            + chr(96) * 3 + 'plotly\n'
            '{"data": [{"type": "scattergeo", "mode": "markers", "name": "Gateway",\n'
            '  "lat": [47.61, 19.08, -33.87, 64.13], "lon": [-122.33, 72.88, 151.21, -21.9],\n'
            '  "text": ["SEA", "BOM", "SYD", "KEF"], "marker": {"size": 8, "color": "#9467bd"},\n'
            '  "hovertemplate": "%{text}<extra></extra>"}],\n'
            ' "layout": {"title": {"text": "Gateway sites"},\n'
            '  "geo": {"projection": {"type": "orthographic", "rotation": {"lon": 20, "lat": 30}},\n'
            '          "showland": true, "showcountries": true}}}\n'
            + chr(96) * 3 + '\n'
            '\n'
            'CHOROPLETH BY COUNTRY -- locations are ISO-3 codes, z is the value,\n'
            'text is the display name. The gotcha: locations/z/text are parallel\n'
            'arrays; a 2-letter code or a country name in "locations" is silently\n'
            'dropped and the country stays grey.\n'
            + chr(96) * 3 + 'plotly\n'
            '{"data": [{"type": "choropleth", "locationmode": "ISO-3",\n'
            '  "locations": ["USA", "DEU", "JPN", "BRA", "IND"], "z": [42, 31, 55, 88, 97],\n'
            '  "text": ["United States", "Germany", "Japan", "Brazil", "India"],\n'
            '  "colorscale": "YlOrRd", "colorbar": {"title": {"text": "p50 ms"}},\n'
            '  "hovertemplate": "%{text}: %{z} ms<extra></extra>"}],\n'
            ' "layout": {"title": {"text": "Median latency to nearest PoP"},\n'
            '  "geo": {"showframe": false, "projection": {"type": "natural earth"}}}}\n'
            + chr(96) * 3 + '\n'
            '\n'
            'CHOROPLETH BY US STATE -- scope "usa" draws only the US (Albers\n'
            'projection with AK/HI insets); locations are 2-letter postal codes.\n'
            + chr(96) * 3 + 'plotly\n'
            '{"data": [{"type": "choropleth", "locationmode": "USA-states",\n'
            '  "locations": ["WA", "CA", "TX", "VA", "OH"], "z": [12, 15, 24, 9, 18],\n'
            '  "colorscale": "Blues", "colorbar": {"title": {"text": "ms"}}}],\n'
            ' "layout": {"title": {"text": "Latency to nearest PoP by state"},\n'
            '  "geo": {"scope": "usa"}}}\n'
            + chr(96) * 3 + '\n'
            '\n'
            'LAYOUT.GEO OPTIONS\n'
            '- projection.type: "natural earth" (default choice for a world map),\n'
            '  "equirectangular", "mercator", "orthographic" (globe), "robinson",\n'
            '  "albers usa" (set automatically by scope "usa").\n'
            '- scope: "world" | "usa" | "europe" | "asia" | "africa" |\n'
            '  "north america" | "south america" -- crops and recentres.\n'
            '- fitbounds: "locations" zooms to the data; omit it for a world view.\n'
            '- showland / showcountries / showcoastlines / showlakes / showrivers\n'
            '  are booleans; leave colours to the renderer (it themes land and\n'
            '  borders for light and dark surfaces).\n'
            '- resolution: only 110 (coarse) outlines ship; a request for 50 is\n'
            '  clamped to 110. Coastlines are simplified, which is fine at world\n'
            '  and continent scale; do not promise street- or city-level detail.\n'
            '\n'
            'CROSS-CUTTING\n'
            '- lat/lon/text/marker.size are parallel arrays: lat[i], lon[i] is one\n'
            '  place. Longitude is east-positive, so the Americas are negative.\n'
            '- Lines between two points follow the great circle, so a SEA-LHR arc\n'
            '  bows north over Greenland. That is correct, not a bug.\n'
            '- There is no basemap imagery (no streets, satellite photo or tiles).\n'
            '  The map is country outlines and your data.\n'
            '- colorscale: plotly.js itself knows 18 names, spelled exactly:\n'
            '  Blackbody, Bluered, Blues, Cividis,\n'
            '  Earth, Electric, Greens, Greys, Hot, Jet, Picnic, Portland, Rainbow,\n'
            '  RdBu, Reds, Viridis, YlGnBu, YlOrRd.\n'
            '  plotly.py names (Plasma, Tealgrn, Sunset, ...) and a "_r" suffix\n'
            '  are translated by the renderer. Any other name is ignored without\n'
            '  an error and the default scale is drawn.\n'
            '- Do not set layout.width/height or paper/plot background; the\n'
            '  renderer sizes and themes the figure.\n'
            '- Rows from analyze/dataset_register: bind a trace to the dataset\n'
            '  instead of copying numbers. Add "dataset": {"url":\n'
            '  "ziya://dataset/<id>", "columns": {"lat": "lat", "lon": "lon",\n'
            '  "text": "name", "marker.size": "traffic"}} to the trace; each key\n'
            '  is a trace attribute (dotted for nested), each value a column.\n'
            '  For a table with one row per link add "segments": {"from":\n'
            '  ["a_lat", "a_lon"], "to": ["b_lat", "b_lon"]} (mode "lines");\n'
            '  columns then repeat per endpoint, so "text" bound to a label\n'
            '  column gives each link its own hover. "groupBy": "band" makes one\n'
            '  trace (and legend entry) per value; "groupStyle": {"<value>":\n'
            '  {"line": {"color": "#d62728"}}} styles each. A misspelt column\n'
            '  fails the render and lists the dataset\'s columns.'
        ),
        'color': '#0ea5e9',
    },
    {
        'id': 'orbit_views',
        'visibility': MODEL_DISCOVERABLE,
        'catalog_description': 'Orbital geometry on a 3D globe: objects from TLEs (SGP4), elements or presets (GEO slot, GPS, Molniya, sun-synchronous), Walker constellations, the Moon, Lagrange points; orbits, ground tracks, coverage footprints, links with range, light time, H3 cells with capacity-limited assignment, a time slider',
        'name': 'Orbits, Coverage & Links (3D globe)',
        'description': 'Draw anything in or near Earth orbit on a draggable globe: satellites from TLEs or elements, constellations, the Moon and Lagrange points, with orbits, ground tracks, coverage circles, links and hexagon cells',
        'keywords': ['satellite', 'satellites', 'orbit', 'orbits', 'tle', 'two-line element',
                     'sgp4', 'orbital elements', 'kepler', 'leo', 'meo', 'geo orbit', 'geostationary',
                     'geosynchronous', 'molniya', 'tundra', 'sun-synchronous', 'polar orbit', 'gps orbit',
                     'constellation', 'walker', 'ground track', 'footprint', 'coverage', 'elevation angle',
                     'ground station', 'beam', 'crosslink', 'inter-satellite link', 'pass', 'visibility',
                     'slant range', 'light time', 'moon', 'lagrange', 'l1', 'l2', 'halo orbit',
                     'hexagon cells', 'h3', 'globe', '3d globe', 'iss', 'route', 'latency',
                     'fiber vs space', 'terminator', 'day and night', 'eclipse', 'field of view',
                     'aperture', 'swath', 'cone', 'partition', 'map colouring'],
        # Recipes are strict JSON (tests/test_orbit_views_skill.py parses them,
        # tests/test_orbit_views_skill_recipes_e2e.py renders them).  The TLEs
        # are real CelesTrak elements for ISS (25544) and HST (20580), epoch
        # 2026-11-04; at 09:25Z the ISS is 64 deg above Wallops.  Fences are
        # assembled from chr(96).
        'prompt': (
            'Render orbital geometry on a draggable 3D globe with an ' + chr(96) * 3
            + 'orbit fence holding\n'
            'one JSON object. Positions come from TLEs (SGP4) or Keplerian elements\n'
            '(two-body + J2) in the browser; nothing is fetched. Use it when altitude\n'
            'matters (orbits, links from space, the Moon); for a flat map of sites\n'
            'and routes use the geo_maps skill instead.\n'
            '\n'
            'SPEC (every key but "type" is optional)\n'
            '  type        "orbit"\n'
            '  time        ISO 8601 UTC. Default: the first object\'s epoch. A TLE is\n'
            '              accurate for days around its epoch, not months.\n'
            '  satellites  [{name, tle: [line1, line2] exactly as published OR\n'
            '               elements: {...} (below),\n'
            '               color, orbit (default true), groundTrack: true |\n'
            '               {minutesBefore, minutesAfter}, footprint: true |\n'
            '               {minElevationDeg}, aperture: {halfAngleDeg, target:\n'
            '               site name | {lat, lon} (default nadir), color}}]\n'
            '  elements    {preset: "geo" | "gps" | "galileo" | "glonass" | "molniya" |\n'
            '              "tundra" | "sso" | "polar"; altitudeKm | semiMajorAxisKm |\n'
            '              periapsisKm + apoapsisKm; eccentricity, inclinationDeg,\n'
            '              raanDeg, argPerigeeDeg, meanAnomalyDeg | trueAnomalyDeg,\n'
            '              longitudeDeg (sub-point at the epoch; the way to place a\n'
            '              GEO slot), sunSynchronous, epoch}. A preset fills defaults;\n'
            '              any key overrides it.\n'
            '  constellations [{name, pattern: "delta" | "star", total, planes,\n'
            '              phasing, altitudeKm, inclinationDeg, ...}] -- a Walker\n'
            '              T/P/F pattern expanded to total satellites named\n'
            '              name-plane-slot\n'
            '  bodies      {moon: true, lagrange: ["earth-moon", "sun-earth" |\n'
            '              {system, points: ["L1", "L2"]}]}\n'
            '  sites       [{name, lat, lon, color}]\n'
            '  links       [{from, to, label, color, width}] -- endpoints are\n'
            '              satellite or site NAMES\n'
            '  autoLinks   true | {minElevationDeg, color}\n'
            '  minElevationDeg  default for footprints and autoLinks (10)\n'
            '  timeline    {minutes, stepSeconds} adds a time slider\n'
            '  view        {lat, lon, altitude}: altitude in Earth radii above the\n'
            '              surface. Leave it out to fit every drawn object, whole\n'
            '              orbits included; a given altitude is used as is\n'
            '  title, height (px)\n'
            '  labelScale  label and dot size multiplier, 0.5-3 (default 1)\n'
            '  cells       H3 hexagons, any mix of: {resolution: 0-15, around:\n'
            '              {lat, lon, radiusKm}, ids: [H3 ids], items: [{id | lat+lon,\n'
            '              demand, label, group}], demand: {h3id: n}, colorBy:\n'
            '              "server" (default) | "partition" | "group", partition: k}.\n'
            '              items/demand add to the cell containing them. Res 3 cells\n'
            '              are ~120 km across, res 4 ~45 km, res 5 ~17 km. Up to 5000.\n'
            '  assignment  {policy: "highest-elevation" (default) | "nearest",\n'
            '              capacity (per server), minElevationDeg, servers:\n'
            '              "satellites" (default) | "sites" | "all", maxRangeKm (reach\n'
            '              of a ground site, 100), show (draw link lines, default\n'
            '              true)}. "beams" / "maxBeamsPerSatellite" are older names.\n'
            '  routes      [{name, via: [names in order], groundMedium: "fiber"\n'
            '              (default) | "vacuum" | fraction of c, pathFactor (>= 1),\n'
            '              extraMs, color}]\n'
            '  sun         true: day/night terminator, subsolar point, and each\n'
            '              object marked sunlit or in the Earth\'s shadow\n'
            '\n'
            'WHAT EACH PIECE MEANS\n'
            '- orbit: the orbit as it sits in space at "time" (a closed ring).\n'
            '  groundTrack: the path traced on the rotating Earth (it does not\n'
            '  close; successive passes shift west).\n'
            '- footprint: ground that sees the satellite at >= minElevationDeg.\n'
            '  Raising the elevation shrinks it.\n'
            '- links: satellite-site and satellite-satellite links are straight\n'
            '  lines through space; site-site links follow\n'
            '  the ground. Hover shows range and one-way light time; a\n'
            '  satellite-site link also shows elevation.\n'
            '- autoLinks: a link from every satellite to every site that sees it\n'
            '  at >= minElevationDeg at the current time. Let the geometry decide\n'
            '  visibility; do not work it out yourself.\n'
            '- A link the Earth blocks (a crosslink between satellites on opposite\n'
            '  sides, or a link to a site below the horizon) draws dashed and adds\n'
            '  a warning; its hover says so.\n'
            '\n'
            'COVERAGE AND VISIBILITY OVER A PASS\n'
            + chr(96) * 3 + 'orbit\n'
            '{"type": "orbit", "title": "ISS pass over Wallops",\n'
            ' "time": "2026-11-04T09:25:00Z",\n'
            ' "satellites": [{"name": "ISS",\n'
            '   "tle": ["1 25544U 98067A   26308.36953014  .00005228  00000+0  10236-3 0  9991",\n'
            '           "2 25544  51.6329 326.3987 0007186 346.7494  13.3304 15.49173979593483"],\n'
            '   "groundTrack": {"minutesAfter": 93}, "footprint": {"minElevationDeg": 10}}],\n'
            ' "sites": [{"name": "Wallops", "lat": 37.94, "lon": -75.47},\n'
            '           {"name": "Kourou", "lat": 5.24, "lon": -52.77},\n'
            '           {"name": "Svalbard", "lat": 78.23, "lon": 15.39}],\n'
            ' "autoLinks": {"minElevationDeg": 10},\n'
            ' "timeline": {"minutes": 93, "stepSeconds": 30}}\n'
            + chr(96) * 3 + '\n'
            '\n'
            'A DOWNLINK, A CROSSLINK TO A RELAY AND A GROUND ROUTE\n'
            'Two LEO objects in different planes rarely see each other (ISS and\n'
            'Hubble have no line of sight at all on this date), so a crosslink\n'
            'example should use a relay the geometry allows, here a GEO slot.\n'
            + chr(96) * 3 + 'orbit\n'
            '{"type": "orbit", "title": "Downlink, relay crosslink, backhaul",\n'
            ' "time": "2026-11-04T09:25:00Z",\n'
            ' "satellites": [\n'
            '  {"name": "ISS", "tle": ["1 25544U 98067A   26308.36953014  .00005228  00000+0  10236-3 0  9991",\n'
            '                          "2 25544  51.6329 326.3987 0007186 346.7494  13.3304 15.49173979593483"]},\n'
            '  {"name": "Relay 41W", "elements": {"preset": "geo", "longitudeDeg": -41}, "orbit": false}],\n'
            ' "sites": [{"name": "Wallops", "lat": 37.94, "lon": -75.47},\n'
            '           {"name": "Kourou", "lat": 5.24, "lon": -52.77}],\n'
            ' "links": [{"from": "ISS", "to": "Wallops", "label": "ISS downlink"},\n'
            '           {"from": "ISS", "to": "Relay 41W", "label": "crosslink to GEO relay", "color": "#c084fc"},\n'
            '           {"from": "Wallops", "to": "Kourou", "label": "terrestrial backhaul"}],\n'
            ' "view": {"lat": 25, "lon": -60}}\n'
            + chr(96) * 3 + '\n'
            'Hover the crosslink: about 38,000 km and 128 ms one way, against\n'
            'the downlink\'s 1.5 ms. A link the Earth blocks is drawn dashed.\n'
            '\n'
            'GEO, MEO AND A HIGHLY ELLIPTICAL ORBIT FROM ELEMENTS\n'
            'No TLE is needed for a nominal orbit. A GEO slot is placed by its\n'
            'longitude; the camera backs off to fit the farthest object.\n'
            + chr(96) * 3 + 'orbit\n'
            '{"type": "orbit", "title": "GEO slot, a GPS-shell orbit and a Molniya orbit",\n'
            ' "time": "2026-11-04T16:00:00Z",\n'
            ' "satellites": [\n'
            '  {"name": "GEO 75W", "elements": {"preset": "geo", "longitudeDeg": -75}},\n'
            '  {"name": "MEO", "elements": {"preset": "gps", "raanDeg": 40, "meanAnomalyDeg": 120}, "groundTrack": true},\n'
            '  {"name": "HEO", "elements": {"preset": "molniya", "raanDeg": 300}, "groundTrack": true}],\n'
            ' "sites": [{"name": "Ashburn", "lat": 39.04, "lon": -77.49}],\n'
            ' "links": [{"from": "Ashburn", "to": "GEO 75W", "label": "uplink"}],\n'
            ' "view": {"lat": 25, "lon": -165}}\n'
            + chr(96) * 3 + '\n'
            'A GEO ground track is a dot; a Molniya track is a figure that dwells\n'
            'over the north near apogee. Hover the link for range and light time\n'
            '(about 120 ms one way to GEO).\n'
            '\n'
            'THE MOON AND LAGRANGE POINTS\n'
            + chr(96) * 3 + 'orbit\n'
            '{"type": "orbit", "title": "The Moon and the Earth-Moon Lagrange points",\n'
            ' "time": "2026-11-04T16:00:00Z",\n'
            ' "bodies": {"moon": true, "lagrange": ["earth-moon"]},\n'
            ' "sites": [{"name": "Goldstone", "lat": 35.43, "lon": -116.89}],\n'
            ' "links": [{"from": "Goldstone", "to": "Moon", "label": "Earth-Moon link"},\n'
            '           {"from": "EM-L1", "to": "EM-L2", "label": "L1 to L2"}],\n'
            ' "view": {"lat": 20, "lon": -26, "altitude": 90}}\n'
            + chr(96) * 3 + '\n'
            'bodies.moon draws the Moon (low-precision ephemeris, about 0.3 deg),\n'
            'enlarged when the view is too far out for its true size to show.\n'
            'bodies.lagrange lists systems ("earth-moon", "sun-earth") or\n'
            '{system, points: ["L1", "L2"]}; points are named EM-L1..L5 and\n'
            'SE-L1..L5 and work as link endpoints. Sun-Earth L4/L5 are an AU away\n'
            'and cannot be fitted in the view; L1/L2 (1.5 million km) can.\n'
            '\n'
            'CELLS AND CAPACITY-LIMITED ASSIGNMENT (H3 hexagons)\n'
            'Each cell is served by at most one server: the best one in reach that\n'
            'still has capacity. Satellites reach a cell above the assignment\n'
            'mask; ground sites (servers "sites" or "all") within maxRangeKm.\n'
            'Cells are taken in order of demand, then elevation or distance, so\n'
            'with too little capacity the busiest cells win and the rest fall back\n'
            'to another server or go unserved. A cell is filled in its server\'s\n'
            'colour (served), red (at capacity: servers in reach but full) or grey\n'
            '(out of reach). Hover a cell for server, elevation, range and light\n'
            'time; the footer counts served cells and load per server. Add a\n'
            'timeline to watch cells move between servers. Use the user\'s H3 ids\n'
            'when they have them. Interference and hysteresis are not modelled.\n'
            + chr(96) * 3 + 'orbit\n'
            '{"type": "orbit", "title": "Pacific Northwest cells from a 48/6/1 Walker constellation",\n'
            ' "time": "2026-11-04T16:00:00Z",\n'
            ' "constellations": [{"name": "demo", "pattern": "delta", "total": 48, "planes": 6, "phasing": 1,\n'
            '                     "altitudeKm": 1200, "inclinationDeg": 53, "orbit": false}],\n'
            ' "cells": {"resolution": 3, "around": {"lat": 47.61, "lon": -122.33, "radiusKm": 600},\n'
            '           "items": [{"label": "Seattle", "lat": 47.61, "lon": -122.33, "demand": 40},\n'
            '                     {"label": "Vancouver", "lat": 49.28, "lon": -123.12, "demand": 30},\n'
            '                     {"label": "Portland", "lat": 45.52, "lon": -122.68, "demand": 25},\n'
            '                     {"label": "Spokane", "lat": 47.66, "lon": -117.43, "demand": 10}]},\n'
            ' "assignment": {"policy": "highest-elevation", "capacity": 16, "minElevationDeg": 35},\n'
            ' "timeline": {"minutes": 20, "stepSeconds": 30},\n'
            ' "view": {"lat": 47, "lon": -121, "altitude": 1.3}}\n'
            + chr(96) * 3 + '\n'
            '\n'
            'COLOURING CELLS: A PARTITION WITH NO TWO NEIGHBOURS ALIKE, OR BY GROUP\n'
            'cells.partition: k (3 to 12) splits the hexagons into k groups so no\n'
            'two neighbours share one (3, 4 and 7 give the classic repeating\n'
            'tilings). cells.colorBy: "group" colours by each item\'s "group" field\n'
            'instead (a region, an owner, a category). Assignment still runs: the\n'
            'outline shows the server and the hover says which.\n'
            + chr(96) * 3 + 'orbit\n'
            '{"type": "orbit", "title": "Three sites serving a 3-way partition",\n'
            ' "cells": {"resolution": 5, "around": {"lat": 47.6, "lon": -122.3, "radiusKm": 50},\n'
            '           "colorBy": "partition", "partition": 3},\n'
            ' "sites": [{"name": "North", "lat": 47.85, "lon": -122.3},\n'
            '           {"name": "Central", "lat": 47.6, "lon": -122.33},\n'
            '           {"name": "South", "lat": 47.35, "lon": -122.25}],\n'
            ' "assignment": {"servers": "sites", "maxRangeKm": 30, "capacity": 12},\n'
            ' "view": {"lat": 47.6, "lon": -122.3, "altitude": 0.12}}\n'
            + chr(96) * 3 + '\n'
            '\n'
            'COMPARING PATHS: A ROUTE ON THE GROUND AGAINST ONE THROUGH SPACE\n'
            'routes lists paths through named sites and objects. A hop between two\n'
            'sites follows the great circle at the groundMedium speed ("fiber", the\n'
            'default, c/1.468; "vacuum"; or a fraction of c), stretched by\n'
            'pathFactor for a real route (1.3 is common for a cable); a hop that\n'
            'touches space is a straight line at c. extraMs adds a fixed delay.\n'
            'A table under the globe gives distance, one-way and round-trip time.\n'
            + chr(96) * 3 + 'orbit\n'
            '{"type": "orbit", "title": "Seattle to London: fibre against a GEO relay",\n'
            ' "time": "2026-11-04T16:00:00Z",\n'
            ' "satellites": [{"name": "Relay 60W", "elements": {"preset": "geo", "longitudeDeg": -60}, "orbit": false}],\n'
            ' "sites": [{"name": "Seattle", "lat": 47.61, "lon": -122.33},\n'
            '           {"name": "London", "lat": 51.51, "lon": -0.13}],\n'
            ' "routes": [{"name": "Fibre, great circle", "via": ["Seattle", "London"]},\n'
            '            {"name": "Fibre, 1.3x route", "via": ["Seattle", "London"], "pathFactor": 1.3},\n'
            '            {"name": "GEO relay", "via": ["Seattle", "Relay 60W", "London"]}],\n'
            ' "view": {"lat": 35, "lon": -60}}\n'
            + chr(96) * 3 + '\n'
            'About 38 ms one way by fibre against about 271 ms through GEO. Light\n'
            'is 1.47x faster in vacuum than in fibre, so a path through space wins\n'
            'only when it is not much longer than the ground one (low orbits).\n'
            '\n'
            'APERTURES AND DAY/NIGHT\n'
            'aperture on a satellite draws a cone of halfAngleDeg to the ground,\n'
            'aimed at nadir or at a site; off nadir the spot stretches along the\n'
            'look direction, and hover gives its size. It is any field of view: a\n'
            'camera, a sensor swath, an antenna, a lamp. sun: true draws the\n'
            'day/night terminator and the subsolar point and marks each satellite\n'
            'sunlit or in the Earth\'s shadow.\n'
            + chr(96) * 3 + 'orbit\n'
            '{"type": "orbit", "title": "Fields of view and the terminator",\n'
            ' "time": "2026-11-04T09:25:00Z", "sun": true,\n'
            ' "satellites": [\n'
            '  {"name": "ISS", "orbit": false, "aperture": {"halfAngleDeg": 3, "target": "Wallops"},\n'
            '   "tle": ["1 25544U 98067A   26308.36953014  .00005228  00000+0  10236-3 0  9991",\n'
            '           "2 25544  51.6329 326.3987 0007186 346.7494  13.3304 15.49173979593483"]},\n'
            '  {"name": "Imager", "elements": {"preset": "sso", "longitudeDeg": -40}, "aperture": {"halfAngleDeg": 10}}],\n'
            ' "sites": [{"name": "Wallops", "lat": 37.94, "lon": -75.47}],\n'
            ' "view": {"lat": 30, "lon": -60, "altitude": 2.6}}\n'
            + chr(96) * 3 + '\n'
            '\n'
            'CROSS-CUTTING\n'
            '- Never invent TLE lines. The digits encode the orbit; a made-up line\n'
            '  draws a wrong orbit with no error. Use TLEs the user gave or a tool\n'
            '  returned (CelesTrak publishes them). Without a TLE, describe the\n'
            '  orbit with "elements" or a preset instead, and say the geometry is\n'
            '  nominal rather than a tracked object.\n'
            '- Elements are two-body plus J2 precession: right for geometry, not for\n'
            '  acquisition. For a real object over days, prefer its TLE.\n'
            '- Up to 200 satellites per fence; extra ones are dropped with a warning.\n'
            '- Problems (bad TLE, unknown link endpoint, decayed satellite) show as\n'
            '  a warning line under the globe; everything else still renders.\n'
            '- Link hovers give vacuum light time. To compare a ground route with a\n'
            '  path through space, use routes, which apply fibre speed on the ground.\n'
            '- Each globe holds a WebGL context; keep to one or two per answer.'
        ),
        'color': '#6366f1',
    },
    {
        'id': 'node_link_diagrams',
        'visibility': MODEL_DISCOVERABLE,
        'catalog_description': 'Input specs for the JSON node-link renderers: network (grouped topology), force-directed (spring layout), joint (typed shapes with labelled links), the d3 basic charts, and chord options beyond names + matrix',
        'name': 'Node-Link Diagrams (network, force-directed, joint, d3)',
        'description': 'Write valid specs for the network, force-directed, joint and d3 fences, and the full chord spec',
        'keywords': ['network', 'topology', 'force-directed', 'force', 'spring layout', 'graph',
                     'node-link', 'joint', 'jointjs', 'd3', 'chord', 'nodes', 'links', 'edges'],
        'prompt': (
            'Four fences take a JSON spec of nodes and links. Pick by what must be shown:\n'
            '- network: undirected topology with named groups (dashed boxes). No arrows.\n'
            '- force-directed: directed graph; every link gets an arrowhead. Draggable.\n'
            '- joint: typed shapes (flowchart, UML, network gear) with labelled links.\n'
            '- d3: bar / line / scatter / bubble from rows; not a graph renderer.\n'
            'None of network or force-directed draws link labels. Use joint, mermaid or\n'
            'graphviz when edges need text.\n\n'
            'NETWORK. Required: "type": "network", "nodes", "links" (may be []).\n'
            'node: id, label, size (radius, default 10), color, group, x, y.\n'
            'link: source, target, weight (stroke width).\n'
            'groups: [{"id", "label", "members": [node ids]}].\n'
            'style: nodeColors {group: color}, nodeFill, nodeStroke, labelColor,\n'
            'linkColor, linkOpacity, fontSize. width/height default 600 x 400.\n'
            'Layout is automatic unless EVERY node has x and y. "directed" is ignored.\n'
            + chr(96) * 3 + 'network\n'
            '{"type": "network", "width": 640, "height": 380,\n'
            ' "nodes": [{"id": "core", "label": "Core router", "size": 22, "group": "core"},\n'
            '           {"id": "sw1", "label": "Switch A", "size": 14, "group": "agg"},\n'
            '           {"id": "h1", "label": "Host 1", "group": "host"},\n'
            '           {"id": "h2", "label": "Host 2", "group": "host"}],\n'
            ' "links": [{"source": "core", "target": "sw1", "weight": 6},\n'
            '           {"source": "sw1", "target": "h1"}, {"source": "sw1", "target": "h2"}],\n'
            ' "groups": [{"id": "rackA", "label": "Rack A", "members": ["sw1", "h1", "h2"]}],\n'
            ' "style": {"nodeColors": {"core": "#1f77b4", "agg": "#ff7f0e", "host": "#2ca02c"}}}\n'
            + chr(96) * 3 + '\n\n'
            'FORCE-DIRECTED. Required: "type": "force-directed", non-empty "nodes", "links".\n'
            'node: id, label, group, size (radius, default 8), color, fx/fy (pin).\n'
            'link: source, target, value (width = sqrt(value)), color.\n'
            'top level: width, height (700 x 500), linkDistance (80), charge (-200),\n'
            'collideRadius. style: background, nodeColors, nodeColor, linkColor,\n'
            'linkOpacity, labelColor, fontSize.\n'
            + chr(96) * 3 + 'force-directed\n'
            '{"type": "force-directed", "linkDistance": 70, "charge": -260,\n'
            ' "nodes": [{"id": "api", "label": "API", "group": 1, "size": 20},\n'
            '           {"id": "db", "label": "Orders DB", "group": 3, "size": 16},\n'
            '           {"id": "q", "label": "Queue", "group": 2}, {"id": "w1", "group": 4}],\n'
            ' "links": [{"source": "api", "target": "db", "value": 16, "color": "#d62728"},\n'
            '           {"source": "api", "target": "q", "value": 9},\n'
            '           {"source": "q", "target": "w1"}, {"source": "w1", "target": "db", "value": 4}]}\n'
            + chr(96) * 3 + '\n\n'
            'JOINT. {"type": "joint", "elements": [...], "connections": [...]}.\n'
            'element: id, type, label, position {x, y}, size {width, height},\n'
            'attrs.body {fill, stroke}, embeds [ids] (container).\n'
            'types: rect circle ellipse diamond hexagon cylinder actor start end process\n'
            'decision subprocess data document note class interface package component\n'
            'module database router switch server firewall cloud.\n'
            'connection: source, target, label, router (normal manhattan metro orthogonal),\n'
            'connector (rounded smooth jumpover straight), attrs.line.strokeDasharray.\n'
            'Auto-layout is always top-to-bottom; set "autoLayout": false and give every\n'
            'element a position for any other arrangement. "grid": false hides the dot grid.\n'
            + chr(96) * 3 + 'joint\n'
            '{"type": "joint",\n'
            ' "elements": [{"id": "start", "type": "start", "label": "Start"},\n'
            '              {"id": "check", "type": "decision", "label": "Valid?"},\n'
            '              {"id": "proc", "type": "process", "label": "Process order"},\n'
            '              {"id": "rej", "type": "rect", "label": "Reject",\n'
            '               "attrs": {"body": {"fill": "#f8d7da", "stroke": "#b02a37"}}}],\n'
            ' "connections": [{"source": "start", "target": "check"},\n'
            '                 {"source": "check", "target": "proc", "label": "yes"},\n'
            '                 {"source": "check", "target": "rej", "label": "no"}]}\n'
            + chr(96) * 3 + '\n\n'
            'D3. {"type": "bar" | "line", "data": [{"label", "value", "color"}]} or\n'
            '{"type": "scatter" | "bubble", "data": [{"x", "y", "size", "label"}]}.\n'
            'One series, no title or legend: prefer vega-lite for anything richer, and\n'
            'the plotly_charts skill for treemap / sunburst.\n\n'
            'CHORD extras: "nodes" + "links" [{source, target, value}] instead of a matrix;\n'
            '"colors" parallel to "names"; "directed": false for symmetric ribbons;\n'
            'style: background, ribbonOpacity, labelColor, fontSize, arcStroke.'
        ),
        'color': '#0ea5e9',
    },
    {
        'id': 'structure_trees',
        'visibility': MODEL_DISCOVERABLE,
        'catalog_description': 'Render labelled trees (forest) and proof trees (bussproofs) in field-standard notation',
        'name': 'Trees & Proof Trees',
        'description': 'Generate labelled trees and inference-rule proof trees in the notation their fields actually use',
        'keywords': ['forest', 'tree', 'syntax-tree', 'syntax tree', 'parse tree',
                     'constituency', 'taxonomy', 'phylogeny', 'decision tree',
                     'game tree', 'bussproofs', 'prooftree', 'proof', 'proof-tree',
                     'derivation', 'natural-deduction', 'sequent', 'typing rule',
                     'inference'],
        # Fence markers are assembled from chr(96) rather than typed as literal
        # backticks: a literal triple backtick in this source terminates the
        # enclosing markdown fence whenever the file is quoted by tooling.
        #
        # Every construct below was verified by COMPILING it through the real
        # renderer.  The first draft of this prompt documented four things that
        # do not work (`roof` without its library, a phantom node as an arrow
        # target, \def to set \fCenter, and no warning about \DisplayProof);
        # tests/test_latex_tree_profiles.py now compiles each claim.
        'prompt': (
            'Render labelled trees with a ' + chr(96) * 3 + 'forest fence and\n'
            'proof trees with a ' + chr(96) * 3 + 'bussproofs fence. Both\n'
            'compile through a local TeX install, and the body is auto-wrapped\n'
            '(forest -> \\begin{forest}, bussproofs -> \\begin{prooftree}), so\n'
            'do NOT add \\documentclass, \\usepackage or \\begin{document} --\n'
            'those are rejected.\n'
            '\n'
            'YOU CANNOT DEFINE MACROS. \\def, \\newcommand, \\renewcommand,\n'
            '\\let, \\edef and \\gdef are all rejected before compiling (they\n'
            'can build unbounded expansions). Write the notation out longhand\n'
            'instead of abbreviating it.\n'
            '\n'
            'WHICH ONE\n'
            '  forest      any tree whose NOTATION matters: constituency and\n'
            '              syntax trees, taxonomies, decision and game trees,\n'
            '              phylogenies, parse trees.\n'
            '  bussproofs  derivations read as premises-over-conclusion:\n'
            '              natural deduction, sequent calculus, typing rules.\n'
            'Prefer graphviz or mermaid when the shape is a generic hierarchy\n'
            'and the field has no notational conventions. forest earns its\n'
            'place through roofs, forked edges and movement arrows -- not\n'
            'through drawing a tree at all.\n'
            '\n'
            '=== forest ===\n'
            'Bracket syntax; a node label runs to the first comma, [ or ]:\n'
            '    [S\n'
            '      [NP [D [the]] [N [dog]]]\n'
            '      [VP [V [barks]]]\n'
            '    ]\n'
            'Node options follow a comma:  [S, draw, red [NP]]\n'
            'Whole-tree styling goes BEFORE the bracket:\n'
            '    for tree={s sep=12pt, l sep=18pt, align=center}\n'
            '    [S [NP] [VP]]\n'
            '\n'
            'THE PARSER TRAP\n'
            '[ ] and , are STRUCTURE, not text. A label containing any of them\n'
            'must be braced, or the tree reshapes silently or aborts:\n'
            '    [{NP, coordinated}]   not   [NP, coordinated]\n'
            '    [{a[i]}]              not   [a[i]]\n'
            '\n'
            'OPTIONS WORTH KNOWING\n'
            '  roof          triangle over an elided constituent:\n'
            '                [NP [the big dog, roof]]\n'
            '                roof goes on the child the triangle covers (the\n'
            '                words), not on the phrase node above it\n'
            '  forked edges  before the bracket, for the forked style used in\n'
            '                syntax and phylogeny trees\n'
            '  name=x        handle for drawing arrows later\n'
            '  tier=t        force nodes onto the same vertical level\n'
            '  align=center  multi-line labels, broken with \\\\\n'
            '  s sep=/l sep= sibling / level separation\n'
            '\n'
            'MOVEMENT AND CO-INDEX ARROWS -- plain TikZ after the tree, still\n'
            'inside the fence. The tree\'s named nodes are in scope:\n'
            '    [CP\n'
            '      [DP, name=wh [what]]\n'
            '      [C [VP [V [saw]] [DP, name=gap [$t$]]]]\n'
            '    ]\n'
            '    \\draw[-Stealth, dashed] (gap) to[out=south west, in=south] (wh);\n'
            'The arrow target must be a REAL node. A ``phantom`` node occupies\n'
            'space without producing a shape, so aiming an arrow at one fails\n'
            'with "No shape named ... is known" -- give the trace an explicit\n'
            'label such as [$t$] and name that.\n'
            '\n'
            '=== bussproofs ===\n'
            'A STACK MACHINE, which is the one thing to get right. \\AxiomC\n'
            'pushes a pending subproof; every inference command CONSUMES\n'
            'pending subproofs and pushes its conclusion:\n'
            '    \\AxiomC      consumes 0, pushes 1\n'
            '    \\UnaryInfC   consumes 1\n'
            '    \\BinaryInfC  consumes 2\n'
            '    \\TrinaryInfC consumes 3\n'
            'Emitting \\BinaryInfC with only one pending subproof is a hard\n'
            'abort with no image, and so is leaving more than one pending at\n'
            'the end. Write the premises left to right, then the inference\n'
            'that joins them:\n'
            '\n'
            '    \\AxiomC{$\\Gamma \\vdash A \\to B$}\n'
            '    \\AxiomC{$\\Gamma \\vdash A$}\n'
            '    \\RightLabel{\\scriptsize $\\to$E}\n'
            '    \\BinaryInfC{$\\Gamma \\vdash B$}\n'
            '\n'
            'DO NOT WRITE \\DisplayProof. The wrapper emits it for you; a\n'
            'second one finds the stack empty and aborts with "Proof tree\n'
            'badly specified".\n'
            '\n'
            'RULES\n'
            '- Node text is TEXT mode: wrap math in $...$.\n'
            '- \\RightLabel and \\LeftLabel go BEFORE the inference command\n'
            '  they annotate, never after.\n'
            '- Line-style modifiers apply to the NEXT line drawn: \\noLine,\n'
            '  \\doubleLine, \\dashedLine, \\solidLine.\n'
            '- \\insertBetweenHyps{\\hskip 1cm} widens the gap between\n'
            '  premises.\n'
            '- \\EnableBpAbbreviations turns on \\AXC \\UIC \\BIC \\RL \\LL,\n'
            '  worth it for a long derivation.\n'
            '\n'
            'SEQUENT STYLE -- the no-C commands align on \\fCenter, which is\n'
            'ALREADY SET to a turnstile for you (you could not define it\n'
            'yourself; see above). Use it as the separator and omit \\vdash:\n'
            '    \\Axiom$\\Gamma \\fCenter A$\n'
            '    \\UnaryInf$\\Gamma \\fCenter A \\vee B$\n'
            'For a different separator (a sequent arrow, say), use the C-form\n'
            'commands and write it inside the math yourself.\n'
            '\n'
            'ALREADY IN THE PREAMBLE (do not re-declare)\n'
            '  amsmath, amssymb  \\dfrac \\text \\mathbb \\vdash \\Gamma\n'
            '  xcolor            svgnames + dvipsnames, so Crimson, Navy and\n'
            '                    Teal resolve; red!60 fractions work as usual\n'
            '  forest libraries  linguistics (roof) and edges (forked edges)\n'
            '  tikz libraries    arrows.meta (-Stealth and friends),\n'
            '                    positioning, calc\n'
            '  siunitx           \\si \\SI \\qty, loaded ONLY IF INSTALLED\n'
            '\n'
            'If a fence comes back as an install notice rather than a diagram,\n'
            'the package is simply absent on this machine\n'
            '(tlmgr install forest bussproofs) -- nothing about the body is\n'
            'wrong, so do not rewrite it.'
        ),
        'color': '#7c3aed',
    },
    {
        'id': 'fretboard_diagrams',
        'visibility': MODEL_DISCOVERABLE,
        'catalog_description': 'Render guitar / ukulele / bass chord-diagram boxes (fretboard grids with dots, barres, fingering)',
        'name': 'Chord Diagrams (fretboard)',
        'description': 'Generate the dotted fretboard chord boxes used on chord charts and lead sheets',
        'keywords': ['guitar', 'ukulele', 'uke', 'bass', 'banjo', 'mandolin', 'chord',
                     'chord diagram', 'chord box', 'chord chart', 'fretboard', 'fret',
                     'barre', 'fingering', 'shape', 'voicing', 'capo'],
        # Fence markers are assembled from chr(96): a literal triple backtick
        # in this source terminates the enclosing fence when quoted by tooling.
        #
        # Every form below was verified by compiling it through the real
        # renderer (tests/test_latex_fretboard.py).
        'prompt': (
            'Render chord-diagram boxes (the dotted fretboard grid a chord chart\n'
            'shows for C, Am, F ...) with a ' + chr(96) * 3 + 'fretboard fence.\n'
            'This is for the SHAPE of a chord on a fretted instrument.  For\n'
            'melody, rhythm or a score use the music renderer; for a chord\n'
            'SYMBOL over a note (Cmaj7 above a staff) use music chordSymbol.\n'
            '\n'
            'Simplest form: one chord per line, name then shape, strings LOW to\n'
            'HIGH, one character per string.  x = muted, 0 = open, digit = fret.\n'
            '\n'
            '  Am x02210\n'
            '  C  x32010\n'
            '  F  133211 barre=1 fingers=134211\n'
            '  A  577655\n'
            '\n'
            'The string count is inferred from the shape: 6 characters draw a\n'
            'guitar box, 4 a ukulele (or bass) box, 5 a banjo.  Ukulele shapes\n'
            'are written G-C-E-A low to high: C is 0003, G7 is 0212, Am is 2000.\n'
            '\n'
            'Frets 10 and above cannot be written compactly: use commas,\n'
            '  D  x,x,12,14,14,12\n'
            '\n'
            'Automatic behaviour (no option needed):\n'
            '  base fret   a shape that fits frets 1-4 gets a thick nut; one that\n'
            '              does not (A 577655) is drawn from its lowest fret with\n'
            '              a "5fr" label, exactly as published charts do\n'
            '  rows        4 frets shown, more if the shape needs them\n'
            '  accidentals write F# / Bb / F♯ / E♭ in the name freely; # and the\n'
            '              Unicode glyphs are typeset as real sharp/flat signs\n'
            '\n'
            'Options, as key=value after the shape (or in [...] on \\chord):\n'
            '  barre=N     thick bar across every string stopped at fret N\n'
            '  fingers=... which finger on each string, same order as the shape,\n'
            '              0 where none (134211); printed under the box\n'
            '  fret=N      force the base fret (overrides the automatic choice)\n'
            '  frets=N     force the number of fret rows shown\n'
            '\n'
            'The equivalent LaTeX macro form is accepted too and is what the\n'
            'shorthand expands to:\n'
            '  \\chord[barre=1,fingers={1,3,4,2,1,1}]{F}{1,3,3,2,1,1}\n'
            'Do not mix the two forms in one fence: a body containing any\n'
            'backslash command is taken as LaTeX and its bare lines are not\n'
            'expanded.\n'
            '\n'
            'Layout: all chords in one fence render as ONE ROW.  For a chord\n'
            'chart of several rows use one fence per row.  Do not write\n'
            '\\begin{tikzpicture}, \\documentclass or \\usepackage -- the\n'
            'preamble (xcolor, tikz, amsmath/amssymb) is supplied by the\n'
            'profile, and TikZ is the only TeX Live dependency, so this works\n'
            'on any install where ' + chr(96) * 3 + 'tikz works.\n'
            '\n'
            'Pairing with a score: a fretboard row of the chord shapes plus a\n'
            + chr(96) * 3 + 'music fence of the strumming rhythm is a great\n'
            'answer to "how do I play X" -- BUT the music fence is a DIFFERENT\n'
            'renderer with its own JSON schema, which is NOT this skill.  Load\n'
            'the music_notation skill FIRST and follow its schema; do not guess\n'
            'it.  In particular the music spec needs "type": "music", its notes\n'
            'are objects ({"keys":["a/3"],"duration":"q"}), and a chord label is\n'
            '"chordSymbol" PER NOTE -- there is no "tracks" or "chordSymbols"\n'
            'field, and the "A3/q" slash-string is the inline music: codespan\n'
            'grammar, not the JSON-block grammar.  A music fence in the wrong\n'
            'shape is silently declined ("No compatible plugin"), so get it from\n'
            'the music_notation skill rather than from memory.\n'
        ),
        'color': '#b45309',
    },
    {
        'id': 'music_notation',
        'visibility': MODEL_DISCOVERABLE,
        'catalog_description': 'Render annotated music notation: inline snippets or complete staves/scores',
        'name': 'Music Notation',
        'description': 'Generate sheet music notation, from a short inline phrase to a full annotated score',
        'keywords': ['music', 'sheet-music', 'notation', 'staff', 'stave', 'score', 'chord',
                     'melody', 'vexflow', 'harp-pedal', 'tablature'],
        'prompt': '''You can render music notation two ways depending on how much you need to show.

**Inline (conversational, no chrome)** — for a short phrase mentioned in passing,
use a single-backtick codespan starting with `music:` followed by VexFlow
EasyScore note syntax (`key/duration` pairs, comma-separated). Renders as a
small inline staff with no border/card, matching how `$x=0$` renders inline
for math:

`music: C4/q, D4/q, E4/q, F4/q`

Duration codes: `w` whole, `h` half, `q` quarter, `8` eighth, `16` sixteenth,
`32` thirty-second, `64` sixty-fourth, `128` (for the fastest ornamental runs).
Append `.` for dotted, and stack dots for double- and triple-dotted values up to
four (`q.` dotted quarter, `q..` double-dotted, `q...` triple-dotted) -- ordinary
in Baroque and Romantic rhythm.  Write the pitch as letter + optional accidental
 + octave with NO slash: `C4` is middle C, `C#5` and `Bb4` carry accidentals.
The duration MUST be one of those codes -- any OTHER value (a code that is not a
duration like `4x`, an out-of-range code like `999`, or a huge integer) is
treated as an error: the fenced block falls back to a quarter note with a console
warning, and the inline form declines to render, rather than freezing the staff.

The PITCH is guarded the same way.  A malformed pitch -- a mistyped accidental
(`ef4` for `Eb4`) or an octave outside the playable range (`C99`) -- makes the
inline form decline to render and fall back to showing the raw text, and the
fenced block drops the bad note with a warning, rather than freezing the staff.
Spell accidentals as `#`, `##`, `b`, `bb` or `n` -- e.g. `Eb4`, `F#5`.

The inline form supports notes only -- there is no annotation syntax. Text
above or below a note requires the fenced block below, whose `annotations`
field does this properly. If you write `^"text"` or `_"text"` inline the form
DECLINES to render and falls back to showing the raw text, rather than
silently dropping the notes after the annotation -- so use the fenced block
for any annotated phrase.

**Complete scores (full chrome, multi-note/multi-voice)** — for anything with
more than a few notes, multiple voices, tablature, or harp pedal diagrams, use
a ```music``` fenced code block with a JSON spec:

```
{
  "type": "music",
  "clef": "treble",                         // treble | bass | alto | tenor | percussion
  "keySignature": "C",                       // e.g. "C", "G", "Bb", "F#"
  "timeSignature": "4/4",
  "notes": [
    {
      "keys": ["c/5"],                       // one entry per note in a chord
      "duration": "q",                       // w h q 8 16 32 64 128, "." adds a dot (up to "q...")
      "annotations": [                       // optional text above/below the note
        {"text": "Cmaj7", "position": "above"}
      ],
      "articulations": ["staccato"],         // see list below
      "ornaments": ["trill"],                // see list below
      "dynamic": "pp",                       // dynamic mark under THIS note
      "harpPedal": "^v-|vv-^"                // optional, see below
    },
    {"keys": ["d/5"], "duration": "q"}
  ],
  "slurs":       [{"from": 0, "to": 2}],                      // phrase curve
  "ties":        [{"from": 0, "to": 1}],                      // same-pitch tie
  "glissandos":  [{"from": 2, "to": 3, "text": "gliss."}],    // pitch slide
  "hairpins":    [{"from": 0, "to": 3, "type": "cresc"}]      // cresc | dim
}
```

## Rests

A rest is a note entry with `"rest": true` and a `duration`; `keys` is not
needed and is ignored if given.  The renderer positions the rest correctly for
the active clef on its own.

```
"notes": [
  {"keys": ["c/5"], "duration": "q"},
  {"rest": true, "duration": "q"},
  {"keys": ["e/5"], "duration": "h"}
]
```

Durations are the same codes as notes: `w h q 8 16 32 64 128`, and `"q."` (or a
double-dotted `"q.."`) for a dotted rest.  A whole-measure silence is one
`{"rest": true, "duration": "w"}`.

Rests occupy beat time exactly as notes do, so count them when filling a bar.
They also occupy an INDEX in the notes array: a slur, tie, hairpin or bracket
referencing note 3 counts rests among the first three entries.  Do not anchor
a slur or tie to a rest — attach spans to the sounding notes on either side.

### Multi-measure rest

In an instrumental PART, a run of empty bars is written as ONE symbol -- a
thick horizontal H-bar with the number of bars above it -- so the player counts
"8 bars rest" from a single mark instead of reading eight identical empty bars.
Use a `measures`-based staff and give the resting bar `"multiRest": N` (the bar
count) and NO notes:

```
{
  "type": "music",
  "clef": "treble",
  "timeSignature": "4/4",
  "measures": [
    {"notes": [{"keys": ["c/5"], "duration": "q"}, {"keys": ["d/5"], "duration": "q"},
               {"keys": ["e/5"], "duration": "q"}, {"keys": ["f/5"], "duration": "q"}]},
    {"multiRest": 8},
    {"notes": [{"keys": ["g/5"], "duration": "h"}, {"keys": ["e/5"], "duration": "h"}]}
  ]
}
```

`multiRest` must be an integer of 1 or more; any other value is skipped with a
console warning.  The bar is silent, so any `notes` given alongside `multiRest`
are ignored.  This is a per-measure field (it lives on a `measures[]` entry),
so it works on any staff of a grand staff as well.

### Key change (modulation)

A piece can change key mid-score.  On a `measures`-based staff give the bar
where the new key begins a `keySignature` (any name the top-level
`keySignature` accepts, e.g. `"G"`, `"Bb"`, `"F#"`); it stays in force until
the next change, exactly as an engraved modulation reads.  The renderer prints
the new signature at that bar -- with the naturals that cancel the old
sharps/flats -- and, from that bar on, filters accidentals against the NEW key
(so, as always, spell every note as its true sounding pitch and let the
renderer decide which accidentals print):

```
{
  "type": "music",
  "clef": "treble",
  "keySignature": "C",
  "timeSignature": "4/4",
  "measures": [
    {"notes": [{"keys": ["e/4"], "duration": "q"}, {"keys": ["g/4"], "duration": "q"},
               {"keys": ["c/5"], "duration": "h"}]},
    {"keySignature": "G",
     "notes": [{"keys": ["d/5"], "duration": "q"}, {"keys": ["b/4"], "duration": "q"},
               {"keys": ["g/4"], "duration": "h"}]}
  ]
}
```

Omit `keySignature` on the first measure (the opening key is set by the
top-level `keySignature`) and on any bar whose key is unchanged.  Like
`timeSignature`, it is a per-measure field, so it works on any staff of a grand
staff.  An unrecognised key name is ignored (the previous key stays in force)
rather than blanking the modulation.

Do not put `articulations`, `dynamic`, `fingering` or `chordSymbol` on a rest;
those belong on sounding notes.

All four span lists take 0-based indices into the `notes` array above.

Dynamics: `ppp pp p mp mf f ff fff sf sfz rfz fp` — attach with a note's
`dynamic` field.  Anything outside that set is dropped with a console warning,
because the renderer can only typeset marks built from f/p/m/s/z/r glyphs.
Use `hairpins` for gradual changes; a hairpin is a wedge spanning notes, not
a per-note mark.

Articulations (a note's `articulations` list): `staccato staccatissimo accent
tenuto marcato fermata-above fermata-below harmonic open-string upbow downbow`.

`harmonic` is the open-circle harmonic indicator used for harp and all string
instruments (a harp harmonic, a violin natural harmonic).  It draws above the
notehead; there is no separate harp-specific name for it.  `open-string` is a
different marking (snap pizzicato), not a harmonic.

Ornaments (a note's `ornaments` list): `trill mordent mordent-inverted turn
turn-inverted`.

Tremolo (a note's `tremolo` field): an integer `1`, `2` or `3` giving the
number of slashes drawn through the note's stem -- a single-note (measured)
tremolo, meaning the note is rapidly repeated (`3` is the common
"as-fast-as-possible" buzz).  It applies to one note or chord:

```json
{ "keys": ["g/4"], "duration": "q", "tremolo": 3 }
```

Use it for a repeated-note tremolo on a single pitch; a two-note (alternating)
tremolo between different pitches is not yet supported.  A value outside 1..3
is ignored.

## Breath marks and caesuras (a note's `breath` field)

Put `breath` on a note to draw a phrasing break ABOVE the staff, just AFTER
that note -- where a wind or vocal player breathes, or (a caesura) the
"railroad-tracks" grand pause:

```json
"notes": [
  {"keys": ["a/4"], "duration": "q", "breath": "comma"},
  {"keys": ["c/5"], "duration": "q", "breath": "caesura"}
]
```

Values: `comma` (the ordinary breath, a small curved comma -- also `true` as a
shorthand), `tick` (a terser slanted stroke), `caesura` (the two parallel
diagonal strokes marking a grand pause -- also `grand-pause`/`railroad`), and
`caesura-curved` (the curved-stroke caesura).  The mark belongs to the gap
after its note, so it is drawn off the note's right edge; an unknown value is
skipped with a warning.

## Accidentals are ABSOLUTE, not inherited from the key signature

A `keys` entry is the SOUNDING pitch, so spell the accidental you want and do
not rely on `keySignature` to supply it.  In Eb major, `"eb/5"` is E-flat and
prints bare (the signature already carries the flat), while `"e/5"` is
E-NATURAL and prints an explicit natural to cancel the signature:

    "keySignature": "Eb",
    "notes": [{"keys": ["eb/5"], "duration": "q"},   // E-flat, no printed sign
              {"keys": ["bb/5"], "duration": "q"},   // B-flat, no printed sign
              {"keys": ["e/5"],  "duration": "q"}]   // E-NATURAL, prints natural

This is the opposite of most text notation input, where a plain letter inherits
the signature.  It is the easiest way to get a whole score wrong: writing the
plain letters of a tune in a flat or sharp key yields the right SHAPE at the
wrong PITCHES, cluttered with a natural on nearly every note.

The check: a diatonic passage in a key with accidentals should render with
almost NO accidentals on the noteheads.  A natural on nearly every note means
the pitches are being cancelled rather than inherited.

An accidental holds for the rest of its BAR: once a note has printed a sharp,
flat or natural, later notes of the SAME pitch (same letter AND octave) in the
same measure print bare, and the sign is re-shown after the next barline --
exactly as published scores engrave it.  Keep spelling every entry as its true
sounding pitch (`"f#/5"` even on the third F-sharp of a bar); the renderer
drops the redundant repeated glyph for you, so you never write a note bare to
suppress a sign.  A DIFFERENT pitch or a changed accidental (an F-natural after
an F-sharp) still prints, since it is new information.

Set `"cautionaryAccidentals": true` on the spec to add courtesy (cautionary)
accidentals -- the parenthesised reminder published editions print when a pitch
altered in one bar returns in the NEXT bar sounding differently.  An `f#/4` in
bar 1 followed by a plain `f/4` in bar 2 gets a parenthesised natural on that
`f`, reassuring the reader the sharp no longer applies across the barline; the
mark is added only to a note that would otherwise print bare (a note carrying
its own accidental is already its own reminder) and only for a one-bar-back
change.  Leave it off for a clean, minimally-marked score; turn it on to match
the Dorico/Finale house style where such reminders are expected.  As always,
keep spelling every note as its true sounding pitch -- the renderer decides
where a courtesy mark is warranted.

A pitchless entry -- no `keys`, or an empty `keys` array -- is drawn as a REST
of its duration, with a console warning.  `{"rest": true}` is the documented
spelling and the one to use; the fallback exists because emitting a note with
no pitch previously hung the renderer for 30s and lost the entire score.

## Beaming

Set `"autoBeam": true` on the spec to beam eighths and shorter into the
meter's natural beat groups.  **Without it every eighth and sixteenth draws an
individual flag**, which is only correct for isolated notes — so any passage
of running eighths wants `autoBeam`.

On a multi-staff score put it at the SPEC level (beside `timeSignature`), not
on a `measures[]` entry, where it has no effect.  A `staves[]` entry may set
its own `autoBeam` to override the spec for that one part — including
`false`, to leave one part flagged while the others beam.

```
{"type": "music", "timeSignature": "4/4", "autoBeam": true, "notes": [ ... ]}
```

Beaming runs per measure, so a group never crosses a barline.  Rests break a
beam group.  Notes a quarter or longer are never beamed, so `autoBeam` is
harmless on music that has none.

By default `autoBeam` groups by the meter's natural beat: a quarter-note beat
in 2/4, 3/4 and 4/4, and a dotted-quarter beat in the compound meters (6/8
beams as two groups of three, 9/8 as three, 12/8 as four).  This follows a
mid-score meter change too: if a later measure sets its own `timeSignature`
(e.g. 4/4 changing to 6/8), the bars after the change beam by the NEW meter's
beat -- the 6/8 bars in dotted-quarter beats, not the opening 4/4's.
`beamGroups` OVERRIDES that default, as [numerator, denominator] pairs -- e.g.
`"beamGroups": [[1, 4]]` forces 6/8 into quarter-note groups instead of its
default dotted-quarter beats.  Each number must be a whole number >= 1; a pair
with a zero or negative value is ignored (a bad entry is skipped and the
remaining valid ones still apply, falling back to the meter's default grouping
if none are left).

For a grouping the automatic pass cannot express, give explicit `beams` by
note index (0-based, into that staff's own note list, counting rests):

```
"beams": [{"from": 0, "to": 3}, {"from": 4, "to": 7}]
```

`beams` is ADDITIVE with `autoBeam`, so use one or the other for any given run
of notes — enabling both over the same notes double-beams them.  A range needs
at least two notes and is skipped with a warning if out of range.

Use the FRIENDLY NAMES above verbatim.  Do not pass raw VexFlow codes such as
`a.` or `a>`, and do not invent names: an unrecognised name is skipped and
warned about rather than guessed at.

`slurs` vs `ties`: a tie joins two notes of the SAME pitch into one sustained
sound; a slur groups DIFFERENT pitches into a phrase.  They look similar but
mean different things, so pick by meaning, not appearance.  A tie between two
CHORDS ties every pitch the two chords share automatically -- one arc per
common note -- so `{"from": 0, "to": 1}` on two C-E-G chords draws three ties,
not one; you do not name the individual notes.

## Tuplets (triplets, quintuplets, ...)

A tuplet fits an unusual number of notes into a beat -- three eighths in the
time of two (an eighth triplet), five in the time of four, and so on.  There is
no duration code for "an eighth of a triplet", so write the notes at their FACE
value and add a `tuplets` span; the renderer both draws the number bracket and
rescales the notes so the group occupies the right amount of time.

```
{
  "type": "music", "timeSignature": "4/4", "autoBeam": true,
  "notes": [
    {"keys": ["c/5"], "duration": "8"},
    {"keys": ["d/5"], "duration": "8"},
    {"keys": ["e/5"], "duration": "8"},
    {"keys": ["f/5"], "duration": "q"},
    {"keys": ["g/5"], "duration": "q"},
    {"keys": ["a/5"], "duration": "q"}
  ],
  "tuplets": [{"from": 0, "to": 2}]
}
```

`from`/`to` are 0-based indices into the note list (counting rests), inclusive,
same as `slurs` and `beams`.  A bare span is a triplet: `num` defaults to the
number of notes and `inSpaceOf` to 2.  Both must be whole numbers from 1 to 99
(they set how the notes' beat time is rescaled); a `num` or `inSpaceOf` of 0, a
negative/fractional value, or an out-of-range count above 99 (no real tuplet is
that dense) is rejected and the tuplet is skipped.  For other tuplets give both:

```
"tuplets": [{"from": 0, "to": 4, "num": 5, "inSpaceOf": 4}]   // quintuplet
```

`ratioed: true` prints the full "5:4" instead of just "5"; `bracketed` forces
the enclosing bracket on or off (default: on for unbeamed notes, off for
beamed); `position` is `above` (default) or `below`.  The number always honours
`position` regardless of stem or beam direction, so a beamed run of high notes
keeps its "3" above the staff, clear of any lyrics or dynamics below.  Beam a
tuplet with `autoBeam` or an explicit `beams` span exactly as you would any
other notes -- tuplets and beams are independent.

## Grace notes (appoggiatura, acciaccatura, ornamental runs)

Attach `graceNotes` to any note for small notes played BEFORE it.  They carry
no beat time, so adding them never shifts where the main notes fall.  Each
grace note gives `keys` and `duration` just like a normal note; set
`slash: true` for the acciaccatura (the "crushed" grace, drawn with a slash
through its stem), and leave it off for the appoggiatura.  Spell any
accidental right in the key, exactly like a main note -- `c#/5`, `bb/4`,
`cn/5` -- and the sharp/flat/natural sign is engraved on the grace notehead
(grace notes are not affected by the key signature, so write the sign you
want to see).

```music
{
  "type": "music", "clef": "treble", "timeSignature": "4/4",
  "notes": [
    {"keys": ["c/5"], "duration": "q", "graceNotes": [{"keys": ["b/4"], "duration": "8"}]},
    {"keys": ["d/5"], "duration": "q", "graceNotes": [{"keys": ["e/5"], "duration": "8", "slash": true}]},
    {"keys": ["e/5"], "duration": "q", "graceNotes": [{"keys": ["f/5"], "duration": "16"}, {"keys": ["g/5"], "duration": "16"}]},
    {"keys": ["c/5"], "duration": "q"}
  ]
}
```

Give two or more grace notes to write an ornamental run; they are beamed
together automatically.  A grace chord uses several `keys` in one grace note,
exactly like a normal chord.  A grace note whose pitch is unspellable (a
mistyped accidental) is dropped with a console warning rather than freezing the
render; a grace chord keeps its other, valid notes.

## Cue notes (small editorial / ossia notes)

Set `cue: true` on a note to engrave it small -- a CUE note, the roughly
two-thirds-size note published scores use for an editorial suggestion, a
colla-parte lead-in, or an ossia alternative.  Unlike a grace note a cue note
KEEPS its beat time and occupies real rhythmic space in the bar; only its
size changes.  The whole note shrinks together -- notehead, stem and flag --
so it stays internally consistent.  Use a number 0.3..1 instead of `true` to
set an explicit scale.

```music
{
  "type": "music", "clef": "treble", "timeSignature": "4/4", "autoBeam": true,
  "notes": [
    {"keys": ["c/5"], "duration": "q"},
    {"keys": ["e/5"], "duration": "8", "cue": true},
    {"keys": ["f/5"], "duration": "8", "cue": true},
    {"keys": ["g/5"], "duration": "q", "cue": true},
    {"keys": ["c/5"], "duration": "q"}
  ]
}
```

`cue` is ignored on a rest (a rest has no notehead to shrink).

## Lyrics (vocal underlay)

Attach a `lyric` to any sounding note to underlay a sung syllable beneath it.
A bare string is the common case; the object form adds verses, word hyphens
and melisma extenders:

```
"notes": [
  {"keys": ["c/5"], "duration": "q", "lyric": {"text": "Twin", "syllabic": "begin"}},
  {"keys": ["c/5"], "duration": "q", "lyric": {"text": "kle", "syllabic": "end"}},
  {"keys": ["g/5"], "duration": "q", "lyric": {"text": "lit", "syllabic": "begin"}},
  {"keys": ["g/5"], "duration": "q", "lyric": {"text": "tle", "syllabic": "end"}}
]
```

One syllable per note.  The renderer aligns every syllable on a single
baseline below the staff (below the dynamics band when a `dynamic` is present),
so the underlay reads as one line across the system.

Split a word across notes with `syllabic`: `begin` on the first syllable,
`middle` on any interior ones, `end` on the last.  `begin`/`middle` draw the
connecting hyphen ("Twin-kle"); `single` (the default) and `end` do not — use
`single` for a whole word sung on one note, and never leave a trailing hyphen
on the last syllable of a word.

For a word held across several notes (a melisma), set `"extend": true` on the
syllable.  The extender line spans the WHOLE melisma — it runs from the
syllable to the last note sung on it, i.e. the note just before the next
syllable in the same verse (or the final note when this is the last syllable),
exactly one continuous line however many notes the word is held over:

```
{"keys": ["a/5"], "duration": "8", "lyric": {"text": "joy", "extend": true}}
```

Multiple verses stack: put `"verse": 2` (3, ...) on the second verse's
syllables and they render on their own line below the first.  Hyphens only
join syllables within the SAME verse.

Do not put a `lyric` on a rest — attach syllables to the sounding notes.

## Fingering and string numbers (per note)

```
{"keys": ["c/5"], "duration": "q", "fingering": "1"}
{"keys": ["c/5"], "duration": "q", "fingering": {"number": "3", "position": "above"}}
{"keys": ["c/5"], "duration": "q", "stringNumber": "3"}
```

A bare `fingering` value sits below the staff (the piano convention);
`position` accepts `above below left right`.  `stringNumber` is for bowed and
plucked instruments and always draws above.

A note's `tremolo` draws measured-tremolo slashes across its stem: `1` = repeat
in eighths, `2` = sixteenths, `3` = thirty-seconds (the count is clamped to
1-3).  `true` is shorthand for a single slash.  It works on single notes and on
chords (the slashes cross the shared stem).

```
{"keys": ["g/4"], "duration": "q", "tremolo": 3}
{"keys": ["c/5", "e/5", "g/5"], "duration": "h", "tremolo": 2}
```

A note's `arpeggio` draws a chord roll -- the vertical wavy line to the left of
a chord meaning "spread the notes instead of striking them together".  Use
`"arpeggio"` (or `true`) for the plain directionless roll, `"arpeggio-up"` /
`"arpeggio-down"` to add the directional arrow published scores use.  Guitar
strokes `"brush-up"` / `"brush-down"` / `"rasgueado-up"` / `"rasgueado-down"`
are also available.  It attaches to the whole chord, so only put it on a note
whose `keys` name two or more pitches; an unknown name is skipped.

```
{"keys": ["c/4", "e/4", "g/4"], "duration": "h", "arpeggio": "arpeggio"}
{"keys": ["d/4", "f/4", "a/4"], "duration": "h", "arpeggio": "arpeggio-up"}
```

## Sustain pedal (piano)

`pedals` is a spec- or staff-level list of sustain-pedal markings, each a
`{"from", "to"}` pair of note indices into the staff's own note list (the same
index convention as `slurs`/`hairpins`): the pedal is pressed at `from` and
released at `to`.  It is drawn on its own band below the staff, beneath the
dynamics.  `style` chooses the notation: `"bracket"` (default) is the modern
line-with-hooks bracket; `"text"` is the older `Ped. ... *`.  Like the other
spans a pedal must stay within one system; one that would cross a line break is
skipped with a console warning.

```
{
  "type": "music", "clef": "bass", "timeSignature": "4/4",
  "notes": [
    {"keys": ["c/3", "e/3", "g/3"], "duration": "q"},
    {"keys": ["d/3", "f/3", "a/3"], "duration": "q"},
    {"keys": ["e/3", "g/3", "c/4"], "duration": "q"},
    {"keys": ["g/3", "c/4", "e/4"], "duration": "q"}
  ],
  "pedals": [{"from": 0, "to": 3}]
}
```

## Labeled chords and triads (per note)

`chordSymbol` accepts a plain string for the simple case, or an object that
reaches the engraved symbols a string cannot express:

```
{"keys": ["c/4"], "duration": "q", "chordSymbol": "Cmaj7"}
{"keys": ["c/4"], "duration": "q",
 "chordSymbol": {"text": "C", "superscript": "maj7"}}
{"keys": ["b/3"], "duration": "q",
 "chordSymbol": {"text": "B", "glyph": "halfDiminished"}}
{"keys": ["g/3"], "duration": "q",
 "chordSymbol": {"text": "V", "superscript": "7", "position": "below"}}
```

Glyphs: `diminished halfDiminished augmented majorSeventh minor + - # b over
leftParen rightParen leftBracket rightBracket`.  These render as real music
symbols (the dim circle, the slashed circle) rather than as letters.

Use `"position": "below"` for roman-numeral harmonic analysis under the
staff; chord charts stay above (the default).

## Placement brackets and trill lines (spec or staff level)

```
"brackets":   [{"from": 0, "to": 3, "text": "8", "superscript": "va"}],
"trillLines": [{"from": 0, "to": 3}]
```

`brackets` draws an 8va/8vb/15ma octave-displacement bracket, or any spanning
direction (`"text": "rit."`).  `position` may be `above` (default) or
`below`; the line is dashed unless `"dashed": false`.

`"hooks"` picks the end-hooks: `"end"` (default, the 8va hook), `"both"` (the
phrase / entry bracket of an ensemble part: a solid line hooked at each end,
no text needed) or `"none"`.

Placement is automatic: a bracket rises to clear the highest note it spans
(a lowered one the lowest), brackets whose ranges overlap are stacked onto
separate bands, and a `tempo` sharing the band is lifted above them.  Add
`"line": N` (stave-line units from the staff) only to override all of that.

```
"brackets": [{"from": 0, "to": 2, "hooks": "both"},   // two hooked phrase brackets
             {"from": 2, "to": 4, "hooks": "both"}]   // overlap -> stacked
```

`trillLines` draws a full trill across a run of notes.  For the default
`trill` wiggle the leading `tr` glyph is added automatically, so a trill line
is self-sufficient — you do NOT need to add a separate ornament:

```
"notes": [{"keys": ["c/5"], "duration": "q"}, ...],
"trillLines": [{"from": 0, "to": 3}]        // renders  tr~~~~~
```

`wiggle` selects the glyph: `trill` (default), `vibrato`, `vibrato-wide`,
`sawtooth`.  The `vibrato`/`sawtooth` wiggles are NOT trills and draw the wavy
line alone (no `tr`).  A per-note `trill` ornament marks ONE note; a trill line
spans a range.  If you put a `trill` ornament on the start note yourself the
auto `tr` is suppressed so it is not printed twice.

## Piano pedal lines (spec or staff level)

```
"pedals": [{"from": 0, "to": 3}]
```

`pedals` draws a piano pedal line beneath the staff, spanning from the note
where the pedal is depressed (`from`) to where it is released (`to`) — the
same `{from, to}` note-index span as slurs and hairpins.  The common damper
pedal is the default; use it under a run of notes that should ring together:

```
"notes": [{"keys": ["c/3","e/3","g/3"], "duration": "q"}, ...],
"pedals": [{"from": 0, "to": 3, "style": "bracket"}]
```

`pedal` chooses which of the three real pedals: `sustain` (default, damper,
right foot), `sostenuto` (middle), or `una-corda` (soft, left).

`style` chooses how a SUSTAIN pedal is drawn: `bracket` (default, the modern
L-shaped line), `text` (the traditional "Ped." … release star ✱), or `mixed`
("Ped." then a bracket).  `style` is ignored for `sostenuto` / `una-corda`,
which always print their own engraved wording ("Sost. Ped." / "una corda").

Add `"line": N` (stave-line units below the staff) to drop the pedal line
clear of lyrics or a dynamic sharing the band.  Like every other span, a
pedal line cannot cross a system break.

## Title block (title, subtitle, composer, lyricist)

Give a complete score a published-style title block with four spec-level
fields.  `title` is centred above the system in large type; `subtitle` is a
smaller centred line beneath it; `composer` is right-aligned and `lyricist`
left-aligned on a credits line below the title.  Any subset may be given —
supply only `title`, or a title with just a composer.

```
{
  "type": "music", "clef": "treble", "keySignature": "D", "timeSignature": "4/4",
  "title": "Ode to Joy",
  "subtitle": "Theme from Symphony No. 9",
  "composer": "Ludwig van Beethoven",
  "lyricist": "Friedrich Schiller",
  "notes": [ ... ]
}
```

These belong on the top-level spec, not on a staff or a note.  On a grand
staff the block spans the whole system.  The renderer reserves the headroom
and pushes the first system down, so the title never collides with the staff,
tempo mark or brackets above it.

## Structural markings (spec level, not per note)

```
{
  "type": "music", "timeSignature": "4/4",
  "tempo": {"name": "Allegro", "duration": "q", "bpm": 132},
  "marks": ["segno", "to-coda"],  // navigation marks, see list below
  "mark": "to-coda",              // single-mark shorthand; `marks` wins
  "beginBar": "repeat-begin",     // opening barline
  "endBar": "repeat-end",         // closing barline
  "voltas": [                     // repeat endings; see below
    {"type": "begin-end", "label": "1.", "measures": [2, 2]},
    {"type": "begin-end", "label": "2.", "measures": [3, 3]}
  ],
  "measureNumber": 12,             // number stamped on the FIRST system only
  "measureNumbers": true,          // number the first bar of EVERY system
                                   // (running count from measureNumber, else 1)
  "pickup": true,                  // first measure is a pickup (anacrusis):
                                   // it is NOT numbered, so the first FULL bar
                                   // is bar 1 (published convention).  Only
                                   // affects numbering; write the short upbeat
                                   // as measures[0] and it engraves as-is.
  "section": "B",                  // rehearsal mark on the OPENING bar; for a
                                   // mark mid-score put "section": "B" on that
                                   // measure instead (boxed above its bar)
  "notes": [ ... ]
}
```

`tempo` renders "Allegro (♩ = 132)".  Give `name` alone for a word-only
marking, or `bpm` alone (`{"bpm": 120}`) for a plain "♩ = 120" -- the beat
unit defaults to a quarter, so `duration` is only needed for a non-quarter
metronome mark (e.g. `{"duration": "8", "bpm": 160}`); `dots` puts
augmentation dots on the beat unit.  `bpm` must be a positive number: a
non-numeric, zero or negative value is ignored (the mark shows the `name`
alone rather than a dangling "♩ =").

A repeat ending is a bracket ("1.", "2.") scoped to the measures of ONE
ending, not the whole line.  A real repeat needs BOTH a 1st and a 2nd
ending, so use the `voltas` LIST (one entry per ending) and anchor each with
a 1-based inclusive measure range over its own bars:

```
"voltas": [
  {"type": "begin-end", "label": "1.", "measures": [2, 2]},
  {"type": "begin-end", "label": "2.", "measures": [3, 3]}
]
```

draws the "1." bracket over measure 2 (before the `repeat-end` barline) and
the "2." bracket over measure 3 (the alternate ending after it).  `type`
chooses the end-hooks: `begin` (left hook, ending continues), `end` (right
hook), `begin-end` (both — a fully-enclosed ending), `mid` (no hooks).  Each
ending must carry its own `measures` range or they overlap.  For a single
ending, one-element `voltas` (or the legacy singular `volta` field, same
object shape) works; a lone `volta` with `measures` omitted falls back to the
measure carrying a `repeat-end` barline, or the last measure.

## Measures and barlines

Barline names, used everywhere a barline is specified: `single double end
final repeat-begin repeat-end repeat-both none`.

`beginBar` / `endBar` at the SPEC level are the OUTER barlines of the whole
system — the far left and far right edges.  A `final` ending barline belongs
here.  A repeat sign usually does NOT: with one measure of music it encloses
everything and there is nothing to repeat.

For music with more than one bar, replace `notes` with a `measures` list.  A
real barline is drawn between each pair, which is what makes repeats and
double bars meaningful:

```
{
  "type": "music", "timeSignature": "4/4",
  "measures": [
    {"notes": [ ...4 beats... ], "endBar": "repeat-end"},
    {"notes": [ ...4 beats... ]},
    {"notes": [ ...4 beats... ]}
  ],
  "endBar": "final"
}
```

The barline between two measures comes from the earlier measure's `endBar`,
or the later one's `beginBar` if that is absent, defaulting to a plain
`single` bar.  Use whichever reads more naturally: `endBar: "repeat-end"`
closes a repeated section, `beginBar: "repeat-begin"` opens one.

A repeated section spanning measures 1-2 of four is therefore:

```
"measures": [
  {"notes": [...], "beginBar": "repeat-begin"},
  {"notes": [...], "endBar": "repeat-end"},
  {"notes": [...]},
  {"notes": [...]}
]
```

Keep `timeSignature` as the meter of ONE bar (`"4/4"`, not `"12/4"` for three
bars) — the renderer does not require the content to sum to it.  Each
measure's `notes` should hold roughly one bar's worth; an over- or underfull
bar still renders rather than failing.

A meter CHANGE mid-score goes on the measure where it begins: give that
measure a `timeSignature` and the new signature is engraved there, then reads
as governing every following bar until the next change (a change persists
forward, exactly as printed scores read).  Do NOT repeat it on later bars in
the same meter.  The spec-level `timeSignature` is the OPENING meter only.

```
{
  "type": "music", "timeSignature": "4/4",
  "measures": [
    {"notes": [ ...4 beats... ]},
    {"timeSignature": "3/4", "notes": [ ...3 beats... ]},
    {"notes": [ ...3 beats... ]},
    {"timeSignature": "4/4", "notes": [ ...4 beats... ]}
  ]
}
```

`measures` works inside a `staves` entry too, for a multi-measure grand staff.
Span indices (`slurs`, `ties`, `brackets`, `hairpins`, `trillLines`, `pedals`)
count notes across the whole staff and ignore the measure divisions, so a slur or
tie may cross a barline.

Prefer a flat `notes` list for a single bar; reach for `measures` as soon as
there are two.

### Long scores wrap onto several systems

A score with many measures no longer stretches into one ever-wider line.  Once
a system exceeds a width budget the renderer starts a new one below it,
re-printing clef, key and time signature exactly as a printed score does at a
line break.  Write the whole movement as ONE spec and let it wrap:

```
{
  "type": "music", "timeSignature": "4/4", "keySignature": "G",
  "measures": [ ...as many bars as the music needs... ]
}
```

Controls, all optional:

- `maxSystemWidth` — px budget for one system (default 1200).  Larger fits
  more bars per line at smaller scale.  The budget is spent by note DURATION,
  not note count: a bar of beamed 16ths or 32nds packs tight and several such
  dense bars share one line, just as they do in engraved scores — you do not
  need a wider budget or manual breaks to keep fast passagework from wrapping
  one-bar-per-line.
- `systemSpacing` — px gap between stacked systems (default 36).
- `"systemBreak": true` on a measure — force a new system there, for a break
  at a musical seam the width budget would not have chosen.  When you place
  breaks, they define the lines: the width budget no longer also breaks inside
  one of them, so lay out a whole score with `systemBreak` alone.
- `justifyLastSystem` — the last system is stretched to the right margin when
  it is at least half full and left at natural width when it is a short tail.
  `true` always stretches it, `false` never does.
- `width` on the spec — pins the canvas and turns wrapping OFF entirely, on
  the basis that an explicit width is you choosing the layout.  A pinned
  width too narrow for the music grows to fit it (still one line), and one
  past the legibility limit is ignored and wrapping turns back on.

A measure with `"notes": []` draws as an empty bar — use it for a bar where a
part is silent and the other hand plays, without inventing a rest.

One real constraint: a span cannot cross a system break.  `slurs`, `ties`,
`glissandos`, `hairpins`, `brackets`, `trillLines`, `pedals`, `tuplets` and explicit
`beams` are drawn between two notes on the SAME line — the underlying
renderer has no way to split one into two partial arcs, and given endpoints on
different systems it would draw a single arc sprawling down the page.  Such a
span is skipped and reported rather than drawn wrongly, so keep phrase marks
inside a line or move the break (`systemBreak`) to suit the phrasing.

On a multi-staff score, give each staff a `shortName` alongside `name`:
the full name is printed beside the first system and the short form beside
each continuation system, as published scores do.

## Multi-measure rest (measure level)

In an instrumental PART, a run of silent bars is NOT written as one empty
whole-rest bar after another -- a published part consolidates them into a
single multi-measure rest: the thick horizontal H-bar with the number of bars
engraved above it, which the player counts once instead of tracking a row of
identical empty measures.  Set `multiRest` on a measure to that bar count
(`multiMeasureRest` is accepted as an alias for the same field):

```
{
  "type": "music", "clef": "treble", "timeSignature": "4/4",
  "measures": [
    {"notes": [{"keys": ["g/4"], "duration": "q"}, ...]},
    {"multiRest": 4},          // ONE H-bar marked "4": four bars of rest
    {"notes": [{"keys": ["c/5"], "duration": "q"}, ...]}
  ]
}
```

- The value is the number of bars the rest stands for (a positive whole
  number).  It replaces the whole bar: any `notes` on that measure are ignored,
  since the bar is silent by definition.
- Prefer this over writing N separate `{"rest": true, "duration": "w"}` bars
  whenever a part rests for two or more consecutive measures -- that is what a
  reader expects to see.
- Works mid-line or as a whole system, and coexists with wrapping, dynamics
  and multi-voice staves.  A non-positive or fractional value is ignored (the
  measure then draws whatever `notes` it carries).

```
"staves": [
  {"clef": "treble", "name": "Flute", "shortName": "Fl.", "measures": [...]},
  {"clef": "bass",   "name": "Cello", "shortName": "Vc.", "measures": [...]}
]
```

Navigation marks (`mark`): `coda segno fine to-coda da-capo
da-capo-al-coda da-capo-al-fine dal-segno dal-segno-al-coda
dal-segno-al-fine`, plus `coda-right` / `segno-right` to place the symbol at
the right of the measure instead of the left.  For a full jump scheme use the
`marks` LIST -- a real D.S./D.C.-al-Coda needs several symbols at once (a
`segno` at the target, a `to-coda` where the jump leaves, a `dal-segno-al-coda`
at the source, and a `coda` at the destination), e.g.
`"marks": ["segno", "to-coda", "dal-segno-al-coda", "coda-right"]`.  The
singular `mark` remains as a shorthand for a single symbol; when both are given,
`marks` wins.  A `tempo` and any navigation mark may be given together: the
tempo is lifted onto its own row above the marks so the two never overprint.
Several marks that anchor to the SAME side of the measure (e.g. a `to-coda`,
a `fine` and a `coda-right`, which all sit at the right) are stacked on
separate rows rather than printed on top of one another, so a full jump scheme
stays legible.

Fermata is an ARTICULATION, not a structural mark: put `fermata-above` in a
note's `articulations`.

## Grand staff (piano, two or more staves)

Replace `notes` with a `staves` list.  Each entry is its own staff with its
own clef, notes and span lists; a brace joins them automatically.  Meter,
tempo, marks and barlines stay at the SPEC level because they belong to the
system as a whole.

```
{
  "type": "music", "timeSignature": "4/4",
  "staves": [
    {"clef": "treble", "notes": [ ... ], "slurs": [{"from": 0, "to": 3}]},
    {"clef": "bass",   "notes": [ ... ]}
  ]
}
```

Span indices are per staff: a slur in the bass staff indexes the bass
staff's own `notes`.  Omitting `clef` defaults the first staff to treble and
the rest to bass, which is the common piano case.

Give a staff a `name` to print its instrument / part label in the left gutter
— essential for any ensemble score, where several staves are otherwise
indistinguishable.  The label is right-aligned before the clef and vertically
centred on the staff; the system insets automatically to make room, so a long
name does not run off the edge.  For a single-staff spec put `name` at the top
level instead (it falls through to the lone staff like `clef` does).

```
{
  "type": "music", "timeSignature": "4/4",
  "staves": [
    {"name": "Violin", "clef": "treble", "notes": [ ... ]},
    {"name": "Viola",  "clef": "alto",   "notes": [ ... ]},
    {"name": "Cello",  "clef": "bass",   "notes": [ ... ]}
  ]
}
```

Harp pedal diagrams: attach a `harpPedal` string to any note using LilyPond's
compact encoding — `^` flat, `-` natural, `v` sharp, one character per pedal
in order D C B | E F G A (the `|` divides left-foot from right-foot pedals).
Renders as a small glyph row above the stave at that note's position.

## Cross-staff beaming (keyboard)

A running keyboard figure often flows from the bass staff up into the treble
(or back) under ONE continuous beam.  A per-staff `beams` / `autoBeam` cannot
join it — each addresses a single staff's own notes — so name the run at the
SPEC level with `crossStaffBeams`.  Each entry lists its members as
`[staffIndex, noteIndex]` pairs into the addressed staves' own `notes`, IN
PLAYING ORDER (left to right), so the beam can thread between staves in the
order the two note lists cannot encode alone.  `stemDirection` ("up" default,
or "down") forces the whole group's stems onto one side, which a beam requires;
"up" places the beam between the staves, the usual keyboard case.

```
{
  "type": "music", "timeSignature": "4/4",
  "staves": [
    {"clef": "treble", "notes": [
      {"keys": ["c/5"], "duration": "8"}, {"keys": ["e/5"], "duration": "8"}]},
    {"clef": "bass", "notes": [
      {"keys": ["c/3"], "duration": "8"}, {"keys": ["g/3"], "duration": "8"}]}
  ],
  "crossStaffBeams": [
    {"stemDirection": "up",
     "notes": [[1, 0], [1, 1], [0, 0], [0, 1]]}
  ]
}
```

Here the run plays bass c3, bass g3, then treble c5, e5 under a single beam.
An out-of-range pair, or a run whose members land on different systems, is
skipped with a warning rather than drawn wrongly.  Only meaningful with
`staves`; on a single staff use `beams` / `autoBeam` instead.

## Cross-staff slurs and ties (keyboard)

When a phrase or a held pitch is passed from one hand's staff into the other,
the arc joining the two notes lives on DIFFERENT staves, which a per-staff
`slurs` / `ties` entry cannot reach — each addresses one staff's own notes.
Name it at the SPEC level with `crossStaffSlurs`.  Each entry has a `from` and
a `to`, and each of those is a `[staffIndex, noteIndex]` pair into the
addressed staff's own `notes`.  `curve` chooses "slur" (default, the phrase arc
between two different pitches) or "tie" (holding ONE sustained pitch across the
staff change).

```
{
  "type": "music",
  "staves": [
    {"clef": "treble", "notes": [
      {"keys": ["g/4"], "duration": "q"}, {"keys": ["c/5"], "duration": "q"}]},
    {"clef": "bass", "notes": [
      {"keys": ["c/3"], "duration": "q"}, {"keys": ["g/4"], "duration": "q"}]}
  ],
  "crossStaffSlurs": [
    {"curve": "slur", "from": [1, 0], "to": [0, 1]},
    {"curve": "tie",  "from": [1, 1], "to": [0, 0]}
  ]
}
```

The slur arcs from bass c3 up to treble c5; the tie holds the g4 shared between
bass n1 and treble n0.  An out-of-range endpoint, or a span whose ends land on
different systems, is skipped with a warning.  Only meaningful with `staves`;
within one staff use `slurs` / `ties`.

## Hand-crossing lines (keyboard, harp)

The straight line a keyboard or harp score draws from a note in one hand's
staff to the note the other hand takes next, usually labelled "l.h." /
"r.h.", is `crossStaffLines` at the SPEC level.  Endpoints are
`[staffIndex, noteIndex]` pairs, as for `crossStaffSlurs`; `text` labels it
beside the lower note, and `"dashed": true` draws it dashed.  Put the
crossed-to note in the OTHER staff's `notes` (that is the hand that plays
it), leaving an empty bar on the first staff if it has nothing else there.

```
"crossStaffLines": [{"from": [0, 4], "to": [1, 5], "text": "l.h."}]
```

Do not use a `glissando` for this: it reads as a pitch slide.  An
out-of-range endpoint, or one on another system, is skipped with a warning.

## Independent voices on one staff (keyboard, SATB, counterpoint)

When two simultaneous lines share a single staff — soprano above alto, or a
melody over an independent inner part — give the staff a `voices` list instead
of `notes`.  Each entry has its own `notes` (or `measures`) and its own
`stemDirection` ("up" / "down"), so the reader follows each line separately.
This is NOT the same as a chord (stacked `keys`): a chord forces one shared
stem and one shared rhythm, so an eighth-note upper line against a quarter-note
lower line can ONLY be written as two voices.  The voices are formatted
together and their notes align vertically by beat.

```
{
  "type": "music", "timeSignature": "4/4",
  "voices": [
    {"stemDirection": "up",   "notes": [
      {"keys": ["e/5"], "duration": "q"}, {"keys": ["f/5"], "duration": "q"},
      {"keys": ["g/5"], "duration": "q"}, {"keys": ["a/5"], "duration": "q"}]},
    {"stemDirection": "down", "notes": [
      {"keys": ["c/4"], "duration": "h"}, {"keys": ["e/4"], "duration": "h"}]}
  ]
}
```

Put `voices` on a `staves[]` entry for a multi-voice staff inside a grand staff
(e.g. a piano right hand carrying two voices).  The staff's own `slurs`, `ties`,
`beams` and `tuplets` address the FIRST voice — a span between two independent
voices is not something the engine can draw.  `autoBeam` beams every voice,
each on its own stem side.  Set forced stem directions on a two-voice staff:
without them the lines overlap ambiguously.

Rests in a multi-voice staff are positioned automatically: the first (upper)
voice's rests are raised off the centre line and the lower voice's are lowered,
so two rests on the same beat sit on their own lines instead of overprinting
into one -- write rests in each voice as usual (`{"rest": true, ...}`) and the
engine offsets them for you.  A single-voice staff keeps its rests centred.

Two spellings express the same multi-voice, multi-measure music, and you may
use whichever nests more naturally:
- VOICE-MAJOR — `voices: [ {stemDirection, measures: [...]}, ... ]` — one list
  per line, each carrying that line's bars (shown above);
- MEASURE-MAJOR — `measures: [ {voices: [...], endBar, ...}, ... ]` — one list
  per bar, each carrying that bar's voices.  Bar-level fields (`endBar`,
  `timeSignature`, `systemBreak`, `multiRest`) stay on the measure and
  apply to every voice in it.

```
{
  "type": "music", "timeSignature": "4/4", "autoBeam": true,
  "measures": [
    {"voices": [
      {"stemDirection": "up",   "notes": [
        {"keys": ["e/5"], "duration": "8"}, {"keys": ["f/5"], "duration": "8"},
        {"keys": ["g/5"], "duration": "8"}, {"keys": ["a/5"], "duration": "8"}]},
      {"stemDirection": "down", "notes": [{"keys": ["c/4"], "duration": "h"}]}]},
    {"endBar": "final", "voices": [
      {"stemDirection": "up",   "notes": [{"keys": ["g/5"], "duration": "h"}]},
      {"stemDirection": "down", "notes": [{"keys": ["e/4"], "duration": "h"}]}]}
  ]
}
```

Guidance:
- Prefer inline `music:` for anything you'd describe in one sentence of music.
- Use the fenced block once you need more than ~4 notes, a chord symbol on
  every note, tablature, or a harp pedal diagram — trying to cram those into
  the inline form produces an unreadable one-liner.
- Don't fabricate `harpPedal` strings unless the user's context specifies
  actual pedal positions; it's a niche feature, not a default decoration.''',
        'color': '#9333ea',
    },
    {
        'id': 'circuit_diagrams',
        'visibility': MODEL_DISCOVERABLE,
        'catalog_description': 'Render circuit / RF / signal-chain schematics with circuitikz (server-side LaTeX)',
        'name': 'Circuit Diagrams',
        'description': 'Generate electronic, RF and signal-chain schematics using circuitikz',
        'keywords': ['circuit', 'schematic', 'circuitikz', 'rf', 'analog', 'transceiver',
                     'mixer', 'amplifier', 'filter', 'oscillator', 'antenna', 'signal-chain',
                     'heterodyne', 'superhet', 'adc', 'dac', 'transistor', 'opamp'],
        'prompt': '''Render circuits with a ```circuitikz``` fenced block.  Compiled by a local
TeX install; the body is auto-wrapped in `circuitikz` (don't add
\\documentclass, \\usepackage or \\begin{document} -- they are rejected).

THE ONE RULE THAT CAUSES MOST FAILURES
--------------------------------------
circuitikz has two different kinds of component and they are NOT
interchangeable.  Using the wrong form fails SILENTLY -- the label renders and
the symbol does not, so you get a valid-looking diagram with invisible parts.

  BIPOLES  -> two terminals, drawn ALONG a path:  \\draw (a) to[amp] (b);
  SHAPES   -> multi-terminal, placed as a NODE:   \\node[mixer] (m) at (x,y){};

Bipoles (use `to[...]`):
  passive    R, C, L, D, switch, battery1, V, I, piezoelectric
  RF/signal  amp, iamp, vamp, bandpass, bandstop, lowpass, highpass, allpass,
             adc, dac, dsp, fft, detector, phaseshifter, vco,
             piattenuator, tattenuator, biast, fiber
  Label a bipole with `l=` (label above/left) or `l_=` (below/right):
      \\draw (0,0) to[amp,l=$LNA$] (2,0) to[bandpass,l_={IF BPF}] (4,0);

Shapes (use `\\node[...]`):
  mixer, adder, oscillator, circulator, wilkinson, splitter, coupler, gyrator,
  antenna, txantenna, rxantenna, bareantenna, dinantenna,
  transistors (nmos, pmos, npn, pnp, njfet, hemt...), logic gates, ground

ANCHORS (getting these wrong puts wires on the wrong side)
----------------------------------------------------------
  mixer / circulator / oscillator -- numbered ports, counter-clockwise from west:
      .1 = west (left)   .2 = south (bottom)   .3 = east (right)   .4 = north (top)
    mixer:      .1 RF in, .3 IF out, .2/.4 LO injection
    circulator: circulates .1 -> .3 -> .2 (clockwise).  For a T/R duplexer:
                antenna on .1, receiver on .3, transmitter on .2
  antenna     -- feed point is `.south`, NOT `.center`:
                    \\node[antenna,anchor=south] (a) at (0,0){};
                    \\draw (a.south) -- (next);
  ground      -- a node placed at the end of a wire: `-- (0,-2) node[ground]{};`

DIRECTIONAL SYMBOLS MIRROR -- draw them left-to-right
-----------------------------------------------------
A bipole whose glyph contains lettering or an arrow is drawn in the direction
of its path, so drawing right-to-left MIRRORS it.  Verified: `to[dac]` drawn
right-to-left renders the letters as "A/D", i.e. it silently becomes an ADC
symbol -- a factually wrong diagram that compiles cleanly.

For a right-to-left signal chain (a transmit path under a receive path), draw
that one segment left-to-right and let the arrows convey flow:
    \\draw (16.7,-2.5) to[dac,l={DAC}] (18.7,-2.5);   % correct D/A glyph
Always label ADC/DAC explicitly so orientation is never the only cue.

ROUTING
-------
Use `|-` / `-|` for orthogonal (Manhattan) routing.  A plain `--` between
points that differ in both x and y draws a DIAGONAL, which looks wrong on a
schematic:
    \\draw[-{Latex[length=2mm]}] (lo.4) |- (7.3,1.5) -| (m.2);   % right
    \\draw (lo.4) -- (m.2);                                      % diagonal

Arrowheads: `\\draw[->]` or `\\draw[-{Latex[length=2mm]}]` for a filled head.

CROSSINGS: EVERY INTERSECTION MUST SAY WHETHER IT CONNECTS
----------------------------------------------------------
Two wires meeting at a point is ambiguous unless marked, and on a schematic
that ambiguity changes what the circuit DOES.  Mark every intersection:

  CONNECTED     -> `\\node[circ] at (x,y){};`   a filled junction dot
  NOT CONNECTED -> a hop (bridge/bypass) in one of the two wires

Draw the hop as an ARC inside the travelling wire's own `\\draw`.  The radius
0.3 matches the default component scale:

    % horizontal traveller hopping a vertical wire at x=xc
    \\draw (x0,y) -- (xc-0.3,y) arc (180:0:0.3) -- (x1,y);
    % vertical traveller hopping a horizontal wire at y=yc
    \\draw (x,y0) -- (x,yc-0.3) arc (270:90:0.3) -- (x,y1);

Arcs chain, so one traveller can hop a whole bus in a single `\\draw`:
    \\draw (0,0) -- (0.7,0) arc (180:0:0.3) -- (1.7,0) arc (180:0:0.3) -- (3,0);

TRAP: `\\node[jump crossing]` is a DECORATION, not a cut.  It paints a hop
glyph on top of whatever is already there -- if you drew the crossed wire with
an ordinary `\\draw`, that wire is still painted straight through the gap and
the crossing stays just as ambiguous as before.  Verified: a `\\draw (0,-1) --
(0,1)` with a `jump crossing` node on top renders the vertical line
continuously THROUGH the arc.  To use the shape you must break the wire
yourself:
    \\draw (0,-1) -- (0,-0.3);          % stop short
    \\node[jump crossing] at (0,0){};
    \\draw (0,0.3) -- (0,1);            % resume past it
Three statements and two magic numbers versus one `\\draw` for the arc form,
which is why the arc is preferred.  (`plain crossing` draws no hop at all --
it is the deliberately-unmarked case, not a bridge.)

T-junctions (three wires, an L or T shape) cannot mean anything but a
connection, so a dot there is technically redundant -- but add it anyway.  Once
EVERY intersection carries either a dot or a hop, a bare crossing is visibly a
mistake instead of something the reader has to reason about.  Two shorthands
place a dot without a separate node:
    \\draw (a) to[C,*-] (b);      % `*` = dot at that end of a bipole
    \\draw (a) to[short,-*] (b);

SIZING AND LABELS
-----------------
    \\ctikzset{RF/scale=0.8}                                    % shape size
    \\tikzset{every node/.append style={font=\\scriptsize}}      % label size
`siunitx` is loaded, so `\\SI{4.7}{\\kilo\\ohm}` works in labels.

Component aliases already provided: `quartz`, `crystal` and `xtal` all resolve
to circuitikz's real `piezoelectric` key.

EXAMPLE -- superheterodyne receiver front end
```circuitikz
\\ctikzset{RF/scale=0.8}
\\tikzset{every node/.append style={font=\\scriptsize}}
\\node[antenna,anchor=south] (ant) at (0,0) {};
\\draw (ant.south) -- (1,0);
\\draw (1,0) to[amp,l={LNA}] (3,0) to[bandpass,l={image BPF}] (5,0);
\\node[mixer] (m) at (6.3,0) {};
\\draw (5,0) -- (m.1);
\\node[oscillator] (lo) at (6.3,-2) {};
\\node[below=3pt] at (lo.south) {LO};
\\draw[-{Latex[length=2mm]}] (lo.4) -- (m.2);
\\draw (m.3) -- (7.6,0);
\\draw (7.6,0) to[bandpass,l={IF BPF}] (9.6,0) to[amp,l={IF amp}] (11.6,0)
      to[adc,l={ADC}] (13.6,0);
```

Guidance:
- Dark mode is handled automatically -- black TeX ink is recoloured on the
  client.  Don't hand-colour components to compensate; if you use colour, use
  it to carry meaning (distinguishing signal paths), and it will be lightened
  for contrast with its hue preserved.
- Plan the layout so wires cross as little as possible, then mark the crossings
  that remain.  A diagram needing many hops usually wants a different layout --
  moving a component or routing a bus around the outside is better than a row
  of bridges.
- Prefer `to[...]` bipoles for anything in a signal chain: the label placement
  is automatic and the wire routing follows the path.
- If a symbol renders as a bare label with no glyph, you almost certainly used
  a bipole as a `\\node` or a shape in a `to[...]`.  Check the lists above
  before assuming the name is wrong.
- For a schematic that is mostly boxes and arrows rather than real components,
  Mermaid or Graphviz is a better fit than circuitikz.''',
        'color': '#14b8a6',
    },
    {
        'id': 'chemistry_diagrams',
        'visibility': MODEL_DISCOVERABLE,
        'catalog_description': 'Render chemical structures, reactions and Lewis structures with chemfig (server-side LaTeX)',
        'name': 'Chemistry Diagrams',
        'description': 'Draw molecular structures, reaction schemes and Lewis structures using chemfig/mhchem',
        'keywords': ['chemistry', 'chemfig', 'molecule', 'structure', 'reaction', 'mhchem',
                     'lewis', 'organic', 'compound', 'bond', 'ring', 'stereochemistry',
                     'skeletal formula'],
        'prompt': '''Render molecules with a ```chemfig``` fenced block.  Compiled by a local TeX
install.  Unlike `circuitikz`/`tikz`, the body is NOT auto-wrapped in an
environment -- write \\chemfig{...} (or \\ce{...}) directly, with no
\\begin{...}/\\end{...}.  \\documentclass, \\usepackage and \\begin{document} are
rejected, same as every other LaTeX fence.

TWO DIFFERENT JOBS -- STRUCTURES VS EQUATIONS
----------------------------------------------
chemfig draws STRUCTURES.  It cannot typeset a reaction equation itself.

  STRUCTURE   -> \\chemfig{...}            skeletal formula, rings, stereochemistry
  EQUATION    -> \\ce{...}   (needs mhchem)  2H2 + O2 -> 2H2O, ionic charges, states

For a PURE equation with no structure drawing, prefer plain KaTeX math
(`$\\ce{2H2 + O2 -> 2H2O}$` or a `$$...$$` block) over the chemfig fence: the
browser's KaTeX bundles the mhchem extension, so \\ce{} there needs no TeX
install at all.  Reach for the `chemfig` fence only when you need an actual
drawn structure, or a structure alongside an equation in the same figure.

BASIC BOND SYNTAX
------------------
  -   single      =   double      ~   triple
  Angle a bond with `-[:ANGLE]` (degrees, counter-clockwise from east):
      \\chemfig{A-[:30]B-[:-30]C}
  A branch is parenthesised; it does not advance the main chain:
      \\chemfig{A(-B)-C}                      % B hangs off A; chain continues A-C
  A ring is `*n(...)` where n is the ring size:
      \\chemfig{*6(-=-=-=)}                    % benzene, alternating bonds

RING-CLOSURE COUNTING -- THE SILENT-FAILURE TRAP
-------------------------------------------------
An under-specified ring is NOT a syntax error.  chemfig draws exactly the
bonds it was given, leaves the ring open, and the compile reports success --
so you get a clean render of a DIFFERENT molecule with nothing in the log to
say so.  The rule:

  standalone ring         *n(...)   needs  n    top-level bonds
  FUSED ring (nested       *n(...)   needs  n-1  (inherits its closing edge
    inside another ring's                        from the ring it nests in)
    parentheses)
  PENDANT ring (nested     *n(...)   needs  n    (hangs off a branch, does
    inside a BRANCH,                             NOT share an edge -- easy
    not a ring)                                  to mistake for fused)

Counting ignores branches, bond options and brace groups, because each can
contain a bond-like character that is not a ring bond: `(-OH)` is a
substituent, `-[:-30]` carries a negative angle, `SO_{4}^{2-}` ends in a
minus sign.  `*5(-(=O)-(=O)-)` LOOKS like five bonds but has three top-level
ring bonds -- a carbonyl-rich ring that reads as complete while it is short.

A ring missing exactly one bond is auto-closed ONLY when unambiguous: an even
ring with strictly alternating bonds (Kekule aromatic).  Everything else
(odd rings, non-alternating, deficits above one, over-specified rings) is
reported as a warning and left untouched -- guessing the bond order of a
missing bond risks a plausible-looking WRONG structure, which is worse than
leaving the gap visible.  Read any warning returned with the image; don't
assume a rendered ring is the ring you intended.

CHARGES AND LONE PAIRS
-----------------------
  \\charge{ANGLE=SYMBOL}{ATOM}          e.g.  \\charge{90=\\oplus}{N}
  \\charge{90=\\|,180=\\|}{O}                two lone pairs on O

The separator between angle and symbol is `=`, not `:` -- `:` is already used
for the unrelated radial-offset field, and for BOND angles elsewhere
(`-[:30]`), which makes `:` the natural but wrong first guess here.  A stray
`:` is auto-repaired to `=`, and a bare TeX symbol (\\oplus, \\ominus, ...) is
auto-wrapped in math mode since \\charge's argument is not math mode by
default -- both corrections are reported alongside the image, so this is a
"good to know", not something you need to hand-fix.

For plain lone pairs, \\lewis{1:5:7:,O} is usually less fiddly than stacking
\\charge marks by angle -- see Lewis structures below.

LEWIS STRUCTURES -- NO EXTRA PACKAGE NEEDED
---------------------------------------------
\\lewis{...} / \\Lewis{...} are available with no extra \\usepackage: they come
from chemfig's OWN bundled module, auto-loaded for you.  Do NOT reach for
chemmacros -- it is not loaded (its dependency closure is 58 packages deep
and breaks fatally on a typical install) and \\lewis is unavailable through
it here regardless.
    \\chemfig{\\lewis{2:6:,O}}                  % oxygen with two lone pairs

REACTION EQUATIONS -- \\ce{} (OPTIONAL PACKAGE)
--------------------------------------------------
\\ce{} comes from mhchem, loaded only if the server's TeX install has it (an
absent optional package degrades that one feature, never the render as a
whole).  If it is missing you'll see it named in an install hint rather than
a bare compile failure.
    \\ce{2H2 + O2 -> 2H2O}                      % reaction
    \\ce{Fe^2+ + 2OH- -> Fe(OH)2 v}              % charges, precipitate arrow
Remember: this typesets an EQUATION, not a drawn structure -- combine it with
a separate \\chemfig{...} in the same fence for a labelled structure-plus-
equation figure.

COLOUR
------
xcolor is preloaded with `svgnames,dvipsnames`, so CSS/SVG names work
directly in \\color{}/\\textcolor{}/\\charge{}: Crimson, Navy, DarkGreen, Teal.
Case matters -- lowercase `navy` is not a name in either set and is a
genuine error, not something the renderer can rescue.
    \\chemfig{*6(-=-*5(-\\color{Crimson}{N}H-=-)=-=)}    % indole, coloured N

ELECTRON-PUSHING ARROWS RENDER AS PNG, NOT SVG -- BY DESIGN
--------------------------------------------------------------
A body using \\chemmove (or a TikZ `remember picture` overlay) is always
rendered to PNG rather than SVG.  This is not a fallback you need to work
around: those constructs resolve coordinates recorded on a PREVIOUS compile
pass, and the SVG driver places them off-canvas, so SVG would compile clean
while silently OMITTING the arrow.  PNG just costs that one diagram its
selectable text and dark-mode recolouring -- expected, not a bug to report.
    \\chemfig{@{a}A-@{b}B}\\chemmove{\\draw[-{Latex[length=2mm]}](a)--(b);}

EXAMPLE -- indole with a coloured heteroatom and lone pairs
```chemfig
\\chemfig{*6(-=-*5(-\\color{Crimson}{N}H-=-)=-=)}
```

EXAMPLE -- reaction equation
```chemfig
\\ce{CH4 + 2O2 -> CO2 + 2H2O}
```

Guidance:
- Dark mode is automatic (light-mode TeX ink is recoloured for the dark
  background, hue preserved) -- don't hand-colour to compensate.
- \\def / \\newcommand / \\let and friends are rejected in every LaTeX fence,
  chemfig included; nothing here needs them.
- If a ring renders but looks like the wrong molecule, recount top-level
  bonds against the standalone/fused/pendant rule above before assuming a
  typo elsewhere -- this is the single most common way a chemfig diagram is
  wrong without erroring.
- For a reaction pathway that is mostly boxes/arrows between named
  compounds rather than real bond drawing, Mermaid or Graphviz may communicate
  the sequence more clearly than forcing it into one chemfig figure.''',
        'color': '#0ea5e9',
    },
]
