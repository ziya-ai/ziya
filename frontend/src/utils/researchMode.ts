/**
 * Research mode: the per-turn selectors (design/research-modes.md).
 *
 * The client resolves each selector conversation -> folder -> project from
 * the saved `researchPreference` on those records and sends the result with
 * the turn.  The server applies it (app/utils/research_mode.py); the
 * vocabulary here must match that file (researchMode.test.ts checks it).
 *
 * At the defaults nothing is sent, and the turn behaves as it did before
 * these selectors existed.
 *
 * Exhaustive is never saved.  It is armed per conversation, in memory, and
 * spent by the next send.
 */
export const SELECTORS = {
  rigor: ['quick', 'standard', 'deep', 'exhaustive'],
  evidence: ['off', 'cited', 'strict'],
  posture: ['educational', 'investigate', 'propose', 'act'],
  output: ['brief', 'conversational', 'report'],
} as const;

export type SelectorKey = keyof typeof SELECTORS;
export type Rigor = typeof SELECTORS.rigor[number];
export type Evidence = typeof SELECTORS.evidence[number];
export type Posture = typeof SELECTORS.posture[number];
export type OutputForm = typeof SELECTORS.output[number];

export interface ResearchSelectors {
  rigor: Rigor;
  evidence: Evidence;
  posture: Posture;
  output: OutputForm;
}

export const DEFAULTS: ResearchSelectors = {
  rigor: 'standard', evidence: 'off', posture: 'act', output: 'conversational',
};

/** Values a record may not hold. */
const UNSAVED: Partial<Record<SelectorKey, readonly string[]>> = { rigor: ['exhaustive'] };

const KEYS = Object.keys(SELECTORS) as SelectorKey[];

export const PRESETS: Record<string, ResearchSelectors> = {
  'Default': { ...DEFAULTS },
  'Quick take': { rigor: 'quick', evidence: 'off', posture: 'investigate', output: 'brief' },
  'Explain it to me': { rigor: 'standard', evidence: 'cited', posture: 'educational', output: 'conversational' },
  'Deep dive': { rigor: 'deep', evidence: 'cited', posture: 'investigate', output: 'conversational' },
  'RCA': { rigor: 'deep', evidence: 'strict', posture: 'investigate', output: 'report' },
};

export const RIGOR_LABEL: Record<Rigor, string> = {
  quick: 'Quick', standard: 'Standard', deep: 'Deep', exhaustive: 'Exhaustive',
};

/** The valid selectors in `raw`.  `saved` drops what a record may not hold. */
export function coerce(raw: unknown, saved = true): Partial<ResearchSelectors> {
  if (!raw || typeof raw !== 'object') return {};
  const out: Record<string, string> = {};
  for (const key of KEYS) {
    const value = (raw as Record<string, unknown>)[key];
    if (typeof value !== 'string') continue;
    if (!(SELECTORS[key] as readonly string[]).includes(value)) continue;
    if (saved && UNSAVED[key]?.includes(value)) continue;
    out[key] = value;
  }
  return out as Partial<ResearchSelectors>;
}

/** Per selector: the first layer that sets it (most specific first), else the default. */
export function resolveResearchMode(layers: unknown[]): ResearchSelectors {
  const picked: Record<string, string> = {};
  for (const layer of layers) {
    for (const [key, value] of Object.entries(coerce(layer))) {
      if (!(key in picked)) picked[key] = value as string;
    }
  }
  return { ...DEFAULTS, ...picked } as ResearchSelectors;
}

export function isDefaultMode(mode: ResearchSelectors): boolean {
  return KEYS.every(k => mode[k] === DEFAULTS[k]);
}

/** What a request carries: null at the defaults. */
export function requestMode(mode: ResearchSelectors): ResearchSelectors | null {
  return isDefaultMode(mode) ? null : mode;
}

/** The selectors that differ between two selections. */
export function changedSelectors(next: ResearchSelectors, from: ResearchSelectors): Partial<ResearchSelectors> {
  const out: Record<string, string> = {};
  for (const key of KEYS) if (next[key] !== from[key]) out[key] = next[key];
  return out as Partial<ResearchSelectors>;
}

/**
 * The preference to store on one layer after `changes` are made there.
 * A selector equal to what the layers outside resolve to is not stored, so
 * the layer keeps inheriting it.  null means the layer stores nothing.
 */
export function layerPatch(
  existing: unknown, changes: Partial<ResearchSelectors>, outer: ResearchSelectors,
): Partial<ResearchSelectors> | null {
  const merged: Record<string, string> = { ...coerce(existing), ...coerce(changes, false) };
  const out: Record<string, string> = {};
  for (const key of KEYS) {
    const value = merged[key];
    if (value === undefined || value === outer[key]) continue;
    if (UNSAVED[key]?.includes(value)) continue;
    out[key] = value;
  }
  return Object.keys(out).length ? (out as Partial<ResearchSelectors>) : null;
}

export function presetNameFor(mode: ResearchSelectors): string | null {
  for (const [name, preset] of Object.entries(PRESETS)) {
    if (KEYS.every(k => preset[k] === mode[k])) return name;
  }
  return null;
}

// ── Exhaustive: armed for one send ────────────────────────────────────────

export const RESEARCH_MODE_CHANGED_EVENT = 'researchModeChanged';
const armedConversations = new Set<string>();

function notify(): void {
  if (typeof window !== 'undefined' && typeof window.dispatchEvent === 'function') {
    window.dispatchEvent(new CustomEvent(RESEARCH_MODE_CHANGED_EVENT));
  }
}

export function armExhaustive(conversationId: string | null | undefined, on: boolean): void {
  if (!conversationId) return;
  const had = armedConversations.has(conversationId);
  if (on === had) return;
  if (on) armedConversations.add(conversationId);
  else armedConversations.delete(conversationId);
  notify();
}

export function isArmed(conversationId: string | null | undefined): boolean {
  return !!conversationId && armedConversations.has(conversationId);
}

/** Spend the arming: true once, then false. */
export function takeArmed(conversationId: string | null | undefined): boolean {
  if (!isArmed(conversationId)) return false;
  armExhaustive(conversationId, false);
  return true;
}
