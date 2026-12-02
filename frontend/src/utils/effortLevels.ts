/**
 * Model effort levels for the footer pulldown.
 *
 * EFFORT_GUIDANCE is the "typical use case" column of Anthropic's
 * effort-levels table (platform.claude.com/docs/en/build-with-claude/effort,
 * read 2026-11-23).  EFFORT_HINT is a few words of the same; keep the two
 * in step when the table changes.
 */
export const EFFORT_ORDER = ['low', 'medium', 'high', 'xhigh', 'max'] as const;
export type Effort = typeof EFFORT_ORDER[number];

export const EFFORT_LABEL: Record<Effort, string> = {
  low: 'Low', medium: 'Medium', high: 'High', xhigh: 'Extra high', max: 'Max',
};

export const EFFORT_HINT: Record<Effort, string> = {
  low: 'simple tasks, fastest',
  medium: 'balanced; agentic work and coding',
  high: 'complex reasoning, hard problems',
  xhigh: 'long agentic runs',
  max: 'deepest reasoning, no token limit',
};

export const EFFORT_GUIDANCE: Record<Effort, string> = {
  low: 'Most efficient. Simpler tasks that need the best speed and lowest costs, such as subagents.',
  medium: 'Balanced approach with moderate token savings. Agentic tasks that require a balance of speed, cost, and performance.',
  high: 'Spends as many tokens as the task needs for excellent results. Complex reasoning, difficult coding problems, agentic tasks.',
  xhigh: 'Extended capability for long-horizon work. Long-running agentic and coding tasks (over 30 minutes) with token budgets in the millions.',
  max: 'Absolute maximum capability with no constraints on token spending. Tasks requiring the deepest possible reasoning and most thorough analysis.',
};

/** The known levels in `supported`, in ladder order. */
export function orderEfforts(supported: unknown): Effort[] {
  if (!Array.isArray(supported)) return [];
  return EFFORT_ORDER.filter(level => supported.includes(level));
}

// POST /api/model-settings defaults these when they are absent, so a body
// without them would reset them.
const REQUIRED = ['temperature', 'max_output_tokens', 'thinking_mode'];
const CARRIED = ['temperature', 'top_k', 'max_output_tokens', 'max_input_tokens', 'thinking_mode'];
const DISPLAYS = ['quiet', 'summary', 'full'];
const THINKING_LEVELS = ['low', 'medium', 'high'];

/**
 * The body for POST /api/model-settings that changes only the effort:
 * the current settings (from /api/current-model) plus the new level.
 * null when the current settings cannot be carried over safely.
 */
export function effortSettingsBody(
  current: Record<string, unknown> | null | undefined, effort: Effort,
): Record<string, unknown> | null {
  if (!current) return null;
  for (const key of REQUIRED) {
    if (current[key] === undefined || current[key] === null) return null;
  }
  const body: Record<string, unknown> = {};
  for (const key of CARRIED) {
    if (current[key] !== undefined && current[key] !== null) body[key] = current[key];
  }
  // Only values the route accepts; anything else would be a 422.
  if (DISPLAYS.includes(current.thinking_display as string)) {
    body.thinking_display = current.thinking_display;
  }
  if (THINKING_LEVELS.includes(current.thinking_level as string)) {
    body.thinking_level = current.thinking_level;
  }
  body.thinking_effort = effort;
  return body;
}
