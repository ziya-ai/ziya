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
 * A choice from the mode button or the footer is for the next question:
 * it is held in memory per conversation (the overlay below) and spent by
 * the next send.  Only what is kept is saved on the conversation, so only
 * that is copied into forks and children.  Exhaustive is never saved.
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
  // Limits on child conversations at Deep and Exhaustive (LIMITS below), as
  // strings.  Absent: the depth's default.
  levels?: string;
  perRound?: string;
  rounds?: string;
}

export const DEFAULTS: ResearchSelectors = {
  rigor: 'standard', evidence: 'off', posture: 'act', output: 'conversational',
};

/**
 * Limits on child conversations, set under Customize at Deep and in the
 * Exhaustive confirmation.  They travel and are kept with the selectors.
 * `levels` is enforced by the server; the other two are guidance to the
 * model.  0 for perRound or rounds means no limit.  Must match
 * app/utils/research_mode.py.
 */
export const LIMITS = { levels: [1, 5], perRound: [0, 16], rounds: [0, 8] } as const;
export type LimitKey = keyof typeof LIMITS;
export type ResearchLimits = Partial<Record<LimitKey, string>>;
export const LIMIT_KEYS = Object.keys(LIMITS) as LimitKey[];
export const DEEP_MAX_LEVELS = 3;
export const DEFAULT_LIMITS: Record<'deep' | 'exhaustive', Record<LimitKey, number>> = {
  deep: { levels: 1, perRound: 6, rounds: 2 },
  exhaustive: { levels: 5, perRound: 0, rounds: 0 },
};

const limitRigor = (mode: ResearchSelectors): 'deep' | 'exhaustive' =>
  (mode.rigor === 'exhaustive' ? 'exhaustive' : 'deep');

/** The limits a mode works to: what is set, else its depth's defaults. */
export function limitsFor(mode: ResearchSelectors): Record<LimitKey, number> {
  const rigor = limitRigor(mode);
  const out = { ...DEFAULT_LIMITS[rigor] };
  for (const k of LIMIT_KEYS) if (mode[k] !== undefined) out[k] = Number(mode[k]);
  if (rigor === 'deep') out.levels = Math.min(out.levels, DEEP_MAX_LEVELS);
  return out;
}

/** The values a stepper offers.  "No limit" (0) is offered at Exhaustive only. */
export function limitRange(mode: ResearchSelectors, key: LimitKey): [number, number] {
  if (limitRigor(mode) === 'exhaustive') return [LIMITS[key][0], LIMITS[key][1]];
  return key === 'levels' ? [1, DEEP_MAX_LEVELS] : [1, LIMITS[key][1]];
}

/** `mode` with one limit set.  A limit at its default is not stored. */
export function withLimit(mode: ResearchSelectors, key: LimitKey, value: number): ResearchSelectors {
  const next = { ...mode };
  if (value === DEFAULT_LIMITS[limitRigor(mode)][key]) delete next[key];
  else next[key] = String(value);
  return next;
}

export function withoutLimits(mode: ResearchSelectors): ResearchSelectors {
  const next = { ...mode };
  for (const k of LIMIT_KEYS) delete next[k];
  return next;
}

/** "up to 4 per round, up to 2 rounds, up to 2 levels"; '' when none is set. */
export function limitsText(mode: ResearchSelectors): string {
  if (mode.rigor !== 'deep' && mode.rigor !== 'exhaustive') return '';
  if (!LIMIT_KEYS.some(k => mode[k] !== undefined)) return '';
  const l = limitsFor(mode);
  const upTo = (n: number, unit: string) => (n ? `up to ${n} ${unit}${n === 1 ? '' : 's'}` : `no limit on ${unit}s`);
  return [`${l.perRound ? `up to ${l.perRound}` : 'no limit'} per round`,
    upTo(l.rounds, 'round'), upTo(l.levels, 'level')].join(', ');
}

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

/** What a preset is called on screen, where it differs from its key. */
export const PRESET_LABEL: Record<string, string> = { 'Default': 'Standard', 'RCA': 'Root cause' };

export const RIGOR_LABEL: Record<Rigor, string> = {
  quick: 'Quick', standard: 'Standard', deep: 'Deep', exhaustive: 'Exhaustive',
};

export const SELECTOR_LABEL: Record<SelectorKey, string> = {
  rigor: 'Depth', evidence: 'Evidence', posture: 'Action', output: 'Answer',
};

export const VALUE_LABEL: Record<SelectorKey, Record<string, string>> = {
  rigor: RIGOR_LABEL,
  evidence: { off: 'Off', cited: 'Cite sources', strict: 'Strict' },
  posture: { educational: 'Explain', investigate: 'Look only', propose: 'Propose', act: 'Act' },
  output: { brief: 'Brief', conversational: 'Normal', report: 'Report' },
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
  for (const key of LIMIT_KEYS) {
    const value = (raw as Record<string, unknown>)[key];
    const n = typeof value === 'number' ? value
      : (typeof value === 'string' && /^\d+$/.test(value)) ? Number(value) : NaN;
    if (Number.isInteger(n) && n >= LIMITS[key][0] && n <= LIMITS[key][1]) out[key] = String(n);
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

/** The selectors not at their default. */
export function nonDefaultKeys(mode: ResearchSelectors): SelectorKey[] {
  return KEYS.filter(k => mode[k] !== DEFAULTS[k]);
}

/** What a request carries: null at the defaults. */
export function requestMode(mode: ResearchSelectors): ResearchSelectors | null {
  return isDefaultMode(mode) ? null : mode;
}

/** The selectors that differ between two selections. */
export function changedSelectors(next: ResearchSelectors, from: ResearchSelectors): Partial<ResearchSelectors> {
  const out: Record<string, string> = {};
  for (const key of KEYS) if (next[key] !== from[key]) out[key] = next[key];
  for (const key of LIMIT_KEYS) {
    const value = next[key];
    if (value !== undefined && value !== from[key]) out[key] = value;
  }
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
  for (const key of LIMIT_KEYS) {
    const value = merged[key];
    if (value !== undefined && value !== outer[key]) out[key] = value;
  }
  return Object.keys(out).length ? (out as Partial<ResearchSelectors>) : null;
}

/**
 * `pref` with `keys` taken out, for the × on the composer chip.  undefined
 * when the layer sets none of them (nothing to write); null when the layer
 * stores nothing afterwards.
 */
export function withoutKeys(
  pref: unknown, keys: Array<SelectorKey | LimitKey>,
): Partial<ResearchSelectors> | null | undefined {
  const kept: Record<string, string> = { ...coerce(pref) };
  if (!keys.some(k => k in kept)) return undefined;
  for (const k of keys) delete kept[k];
  return Object.keys(kept).length ? (kept as Partial<ResearchSelectors>) : null;
}

export function presetNameFor(mode: ResearchSelectors): string | null {
  for (const [name, preset] of Object.entries(PRESETS)) {
    if (KEYS.every(k => preset[k] === mode[k])) return name;
  }
  return null;
}

/** The name the mode button and chip show: a preset, the one value that
 *  differs, or "Custom". */
export function modeName(mode: ResearchSelectors): string {
  if (mode.rigor === 'exhaustive') return RIGOR_LABEL.exhaustive;
  const preset = presetNameFor(mode);
  if (preset) return PRESET_LABEL[preset] ?? preset;
  const off = nonDefaultKeys(mode);
  return off.length === 1 ? VALUE_LABEL[off[0]][mode[off[0]]] : 'Custom';
}

export function sendLabel(rigor: Rigor): string {
  return rigor === 'standard' ? 'Send' : `Send ${rigor}`;
}

// ── Where each selector comes from ────────────────────────────────────────

export type ModeSource = 'question' | 'conversation' | 'folder' | 'project' | 'default';

export const SOURCE_LABEL: Record<ModeSource, string> = {
  question: 'this question', conversation: 'this conversation',
  folder: 'folder default', project: 'project default', default: 'default',
};

const SOURCE_RANK: Record<ModeSource, number> = {
  default: 0, question: 1, conversation: 2, folder: 3, project: 4,
};

/** Per selector, the layer its value comes from.  `layers` is
 *  [conversation, folder, project]. */
export function selectorSources(
  overlay: Partial<ResearchSelectors> | null, layers: unknown[],
): Record<SelectorKey, ModeSource> {
  const names: ModeSource[] = ['conversation', 'folder', 'project'];
  const sets = layers.map(l => coerce(l));
  const held = coerce(overlay, false);
  const out = {} as Record<SelectorKey, ModeSource>;
  for (const key of KEYS) {
    if (key in held) { out[key] = 'question'; continue; }
    const at = sets.findIndex(s => key in s);
    out[key] = at >= 0 ? names[at] : 'default';
  }
  // A limit is listed only where one is set.
  for (const key of LIMIT_KEYS) {
    const at = sets.findIndex(s => key in s);
    if (key in held) (out as Record<string, ModeSource>)[key] = 'question';
    else if (at >= 0) (out as Record<string, ModeSource>)[key] = names[at];
  }
  return out;
}

/** How long the mode on screen lasts: the longest-lived source among the
 *  selectors not at their default.  A mode never reads "this question"
 *  while part of it is kept. */
export function modeLifetime(mode: ResearchSelectors, sources: Record<SelectorKey, ModeSource>): ModeSource {
  let best: ModeSource = 'default';
  for (const k of nonDefaultKeys(mode)) {
    if (SOURCE_RANK[sources[k]] > SOURCE_RANK[best]) best = sources[k];
  }
  return best;
}

/**
 * How the two boxes under the mode button open: what is kept now.  Keep is
 * checked only when nothing on screen is for this question alone; the
 * Action box is checked only when Action is kept on this conversation.
 * It used to open checked for a fresh pick, so a Quick take chosen for
 * one question left Look only on the conversation, the chip read
 * "Quick take · this conversation", and forks copied it (2026-12-07).
 */
export function keepBoxes(
  mode: ResearchSelectors, sources: Record<SelectorKey, ModeSource>, keptHere: boolean,
): { keepAll: boolean; keepAction: boolean } {
  const where = sources as Record<string, ModeSource>;
  const held = [...nonDefaultKeys(mode), ...LIMIT_KEYS].some(k => where[k] === 'question');
  return { keepAll: keptHere && !held, keepAction: sources.posture === 'conversation' };
}

/** Whether the Action box can change anything: a restricted Action kept on
 *  this conversation or held for the next question.  A folder or project
 *  default is changed in Settings. */
export function actionBoxShown(mode: ResearchSelectors, sources: Record<SelectorKey, ModeSource>): boolean {
  return mode.posture !== 'act'
    && (sources.posture === 'conversation' || sources.posture === 'question');
}

// ── A choice from the mode button ─────────────────────────────────────────

/**
 * What a choice writes: `pin`, the conversation's saved preference (null:
 * nothing), and `overlay`, what is held for the next question only.
 * `keepAll` keeps the whole choice; otherwise a restricted Action is kept
 * when `keepAction` (the box that checks itself, design/research-modes.md)
 * and the rest is for the next question.  `outer` is what the folder and
 * project resolve to.  Exhaustive is never kept.
 */
export function planChoice(
  next: ResearchSelectors, keepAll: boolean, keepAction: boolean, outer: ResearchSelectors,
): { pin: Partial<ResearchSelectors> | null; overlay: Partial<ResearchSelectors> } {
  // Exhaustive's limits are for its one question, like Exhaustive itself.
  const kept: Partial<ResearchSelectors> = keepAll
    ? (next.rigor === 'exhaustive' ? withoutLimits(next) : { ...next })
    : (keepAction && next.posture !== 'act') ? { posture: next.posture } : {};
  const pin = layerPatch(null, kept, outer);
  return { pin, overlay: changedSelectors(next, resolveResearchMode([pin, outer])) };
}

// ── The next question: an overlay on the saved mode ───────────────────────

export const RESEARCH_MODE_CHANGED_EVENT = 'researchModeChanged';
const overlays = new Map<string, Partial<ResearchSelectors>>();

function notify(): void {
  if (typeof window !== 'undefined' && typeof window.dispatchEvent === 'function') {
    window.dispatchEvent(new CustomEvent(RESEARCH_MODE_CHANGED_EVENT));
  }
}

/** What is held for this conversation's next question, or null. */
export function armedOverlay(conversationId: string | null | undefined): Partial<ResearchSelectors> | null {
  const o = conversationId ? overlays.get(conversationId) : undefined;
  return o ? { ...o } : null;
}

/** Hold `overlay` for the next question; null or {} disarms. */
export function armOverlay(
  conversationId: string | null | undefined, overlay: Partial<ResearchSelectors> | null,
): void {
  if (!conversationId) return;
  const clean = coerce(overlay, false);
  const had = overlays.get(conversationId) ?? {};
  if ([...KEYS, ...LIMIT_KEYS].every(k => had[k] === clean[k])) return;
  if (Object.keys(clean).length) overlays.set(conversationId, clean);
  else overlays.delete(conversationId);
  notify();
}

/** Spend the overlay: returned once, then null. */
export function takeOverlay(conversationId: string | null | undefined): Partial<ResearchSelectors> | null {
  const o = armedOverlay(conversationId);
  if (o) armOverlay(conversationId, null);
  return o;
}

/**
 * Arm or disarm Exhaustive.  Its limits are always written out, defaults
 * included, so a limit kept for Deep on the conversation is not applied to
 * the Exhaustive run.
 */
export function armExhaustive(
  conversationId: string | null | undefined, on: boolean, limits?: ResearchLimits,
): void {
  const o = armedOverlay(conversationId) ?? {};
  if (on) {
    const explicit: ResearchLimits = {};
    for (const k of LIMIT_KEYS) explicit[k] = String(DEFAULT_LIMITS.exhaustive[k]);
    armOverlay(conversationId, { ...o, rigor: 'exhaustive', ...explicit, ...(limits ?? {}) });
  } else if (o.rigor === 'exhaustive') {
    delete o.rigor;
    for (const k of LIMIT_KEYS) delete o[k];
    armOverlay(conversationId, o);
  }
}

export function isArmed(conversationId: string | null | undefined): boolean {
  return armedOverlay(conversationId)?.rigor === 'exhaustive';
}

/** Spend the overlay; true when it armed Exhaustive. */
export function takeArmed(conversationId: string | null | undefined): boolean {
  return takeOverlay(conversationId)?.rigor === 'exhaustive';
}

// ── The mode a turn ran at, on its answer ─────────────────────────────────

/**
 * Saved on an assistant message as `turnMode`: the selectors its turn ran
 * at, defaults included.  `oneShot`: part of it was for that question only.
 * `childOf`: the turn was one avenue of such an investigation (server-set).
 */
export type TurnModeStamp = ResearchSelectors & { oneShot?: boolean; childOf?: 'deep' | 'exhaustive' };

/** The stamp for a turn sent at `mode`, with `held` what was for it alone. */
export function turnStamp(mode: ResearchSelectors, held: Partial<ResearchSelectors> | null): TurnModeStamp {
  const stamp: TurnModeStamp = {
    rigor: mode.rigor, evidence: mode.evidence, posture: mode.posture, output: mode.output,
  };
  if (KEYS.some(k => held?.[k] !== undefined)) stamp.oneShot = true;
  return stamp;
}

/** A stored stamp, or null for a message that has none (older answers). */
export function readTurnMode(raw: unknown): TurnModeStamp | null {
  if (!raw || typeof raw !== 'object') return null;
  const picked = coerce(raw, false) as Record<string, string>;
  const stamp = { ...DEFAULTS } as Record<string, unknown>;
  for (const k of KEYS) if (picked[k] !== undefined) stamp[k] = picked[k];
  const r = raw as Record<string, unknown>;
  if (r.oneShot === true) stamp.oneShot = true;
  if (r.childOf === 'deep' || r.childOf === 'exhaustive') stamp.childOf = r.childOf;
  return stamp as unknown as TurnModeStamp;
}

type StampableMessage = { role?: string; turnStatus?: unknown; heldForApply?: boolean; turnMode?: unknown };

/** `message` with the stamp, when it is a response of the turn (not an
 *  error banner) and carries none yet. */
export function stampTurnMode<T extends StampableMessage>(message: T, stamp: TurnModeStamp): T {
  if (message.role !== 'assistant' || message.turnMode) return message;
  if (!message.turnStatus && !message.heldForApply) return message;
  return { ...message, turnMode: stamp };
}

/** The pill on an answer where the mode changed.  Fixed once the answer
 *  is saved: it never depends on what the composer is set to. */
export interface TurnMark {
  rigor: Rigor;
  text: string;
  details: string;
}

const stampName = (s: TurnModeStamp): string =>
  (s.childOf ? `${RIGOR_LABEL[s.childOf]} avenue` : modeName(s));

const sameStamp = (a: TurnModeStamp, b: TurnModeStamp): boolean =>
  KEYS.every(k => a[k] === b[k]) && a.childOf === b.childOf;

/**
 * The mark for an answer at `cur` that follows one at `prev`.  null when
 * nothing changed, or when the first stamped answer ran at the defaults.
 */
export function markAgainst(cur: TurnModeStamp | null, prev: TurnModeStamp | null): TurnMark | null {
  if (!cur) return null;
  if (prev ? sameStamp(cur, prev) : (isDefaultMode(cur) && !cur.childOf)) return null;
  const settings = nonDefaultKeys(cur).map(k => `${SELECTOR_LABEL[k]}: ${VALUE_LABEL[k][cur[k]]}`);
  return {
    rigor: cur.rigor,
    text: stampName(cur) + (cur.oneShot ? ' · that question only' : ''),
    details: ['This answer ran at:', ...(settings.length ? settings : ['every setting at its default'])]
      .join('\n'),
  };
}

/** The stamp of the nearest stamped answer before `before`. */
export function lastTurnStamp(messages: ReadonlyArray<StampableMessage>, before: number): TurnModeStamp | null {
  for (let i = Math.min(before, messages.length) - 1; i >= 0; i--) {
    const stamp = messages[i]?.role === 'assistant' ? readTurnMode(messages[i].turnMode) : null;
    if (stamp) return stamp;
  }
  return null;
}

/** The mark for messages[index], or null. */
export function turnMarkFor(messages: ReadonlyArray<StampableMessage>, index: number): TurnMark | null {
  const m = messages[index];
  if (m?.role !== 'assistant') return null;
  return markAgainst(readTurnMode(m.turnMode), lastTurnStamp(messages, index));
}

// The turn streaming now.  The composer chip cannot show it: what was
// chosen for one question is spent when the question is sent.
const running = new Map<string, TurnModeStamp>();

export function noteRunningTurn(conversationId: string | null | undefined, stamp: TurnModeStamp | null): void {
  if (!conversationId) return;
  if (stamp) running.set(conversationId, stamp);
  else if (!running.delete(conversationId)) return;
  notify();
}

/**
 * The stamp and mark of the answer streaming in `conversationId`: what this
 * tab sent, else the stamp on the server's checkpoint of a server-started
 * turn (the last message, `turnStatus: 'streaming'`).
 */
export function liveTurn(
  messages: ReadonlyArray<StampableMessage>, conversationId: string | null | undefined,
): { stamp: TurnModeStamp | null; mark: TurnMark | null } {
  const last = messages[messages.length - 1];
  const checkpoint = last?.role === 'assistant' && last.turnStatus === 'streaming';
  const stamp = (conversationId ? running.get(conversationId) : undefined)
    ?? (checkpoint ? readTurnMode(last.turnMode) : null);
  const prev = lastTurnStamp(messages, checkpoint ? messages.length - 1 : messages.length);
  return { stamp, mark: markAgainst(stamp, prev) };
}

/** The one line above the composer (TurnModeNote). */
export interface ComposerNote {
  rigor: Rigor;
  /** The answer is streaming now. */
  live: boolean;
  name: string;
  oneShot: boolean;
  /** What the next question will run at. */
  next: string;
}

/**
 * Shown when the answer on screen and the next question differ: the answer
 * streaming now, else the conversation's last answer, ran at another mode
 * than `next` (useResearchMode().mode).  null when they match, or when the
 * last answer carries no stamp.
 */
export function composerNote(
  messages: ReadonlyArray<StampableMessage>, conversationId: string | null | undefined,
  next: ResearchSelectors,
): ComposerNote | null {
  const live = liveTurn(messages, conversationId).stamp;
  let stamp = live;
  for (let i = messages.length - 1; !stamp && i >= 0; i--) {
    if (messages[i]?.role !== 'assistant') continue;
    stamp = readTurnMode(messages[i].turnMode);
    break;
  }
  if (!stamp || KEYS.every(k => stamp![k] === next[k])) return null;
  return {
    rigor: stamp.rigor, live: !!live, name: stampName(stamp),
    oneShot: !!stamp.oneShot, next: modeName(next),
  };
}
