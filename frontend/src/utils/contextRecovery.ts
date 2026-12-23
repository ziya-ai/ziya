/**
 * Client half of context overflow recovery
 * (design/context-overflow-recovery.md).
 *
 * When a refused prompt could not be recovered, the server's error frame
 * carries a recovery record (app/utils/overflow_recovery.plan).  chatApi
 * stashes it; showError takes it and adds a message whose `contextRecovery`
 * field the transcript renders as ContextRecoveryCard.  This module holds
 * what the card computes: projections for both destinations as boxes
 * change, and which messages a turn number stands for.
 */
import type { Message } from './types';

/** The retry handler (StreamedContent) strips messages containing this. */
export const RETRY_MARKER = 'context-error-retry-button';

export interface RecoveryStep {
    kind: string; summary: string; items: any[]; savedTokens: number; undoable: boolean;
}
export interface RecoveryItem {
    path?: string; tokens: number; owner?: string; lastTouch?: number | null;
    turn?: number; preview?: string; preselected?: boolean;
}
export interface RecoveryOption {
    id: string; appliesTo: string; savedTokens: number; preselected: boolean; items: RecoveryItem[];
}
export interface RecoveryRecord {
    turnStartedBy: string; decidedBy?: string; outcome?: string;
    limit: number; fitTokens?: number; turnCount?: number; projectedTokens?: number;
    /** Every refused request of the turn, oldest first; `recovery` is what
     *  was done about it (`fold`, `fold+shed_results`, `hold:mute+files`). */
    attempts: { iteration: number; tokens: number; outcome: string; error?: string; recovery?: string }[];
    steps: RecoveryStep[];
    breakdown: {
        filesSelected: number; filesAuto: number; toolOutputEarlier: number;
        toolOutputThisTurn: number; chat: number; toolsAndSkills: number; ast: number;
        dominant?: string; largest: { kind: string; ref: string | number; tokens: number }[];
    };
    options: RecoveryOption[];
    destinations: {
        resume?: { projectedTokens: number; fits: boolean };
        handoff?: {
            projectedTokens: number; fits: boolean; hasDraft?: boolean;
            projectedWithAllFiles?: number; projectedWithNoFiles?: number;
        };
    };
    recommendation?: { destination: string | null; optionIds: string[]; because: string } | null;
    notNeeded?: string[];
}

export interface RecoveryChoices {
    removeAutoFiles: boolean;
    removeFiles: string[];
    muteTurns: number[];
}

export function isRecoveryRecord(v: any): v is RecoveryRecord {
    return !!v && typeof v === 'object' && typeof v.limit === 'number'
        && Array.isArray(v.attempts) && Array.isArray(v.steps) && Array.isArray(v.options)
        && !!v.breakdown && !!v.destinations;
}

// ── from the error frame to the transcript ──────────────────────────────

const pending = new Map<string, RecoveryRecord>();

export function stashRecovery(conversationId: string, record: unknown): void {
    if (!conversationId) return;
    if (isRecoveryRecord(record)) pending.set(conversationId, record);
    else pending.delete(conversationId);
}

export function takeRecovery(conversationId: string): RecoveryRecord | null {
    const record = pending.get(conversationId) ?? null;
    pending.delete(conversationId);
    return record;
}

/** Text of the message that carries the record.  Never shown when the card
 *  renders; plain so that any other reader of the message sees a sentence. */
export function recoveryMessageContent(): string {
    return `<!-- ${RETRY_MARKER} -->\nThe prompt did not fit in the model's context window.`;
}

// ── projections ─────────────────────────────────────────────────────────

export const option = (record: RecoveryRecord, id: string): RecoveryOption | undefined =>
    record.options.find(o => o.id === id);

/** Selected files no finished turn has used: never written, read by a tool
 *  or named in a reply.  The card removes them with one box. */
export const unreferencedFiles = (record: RecoveryRecord): RecoveryItem[] =>
    (option(record, 'remove_selected_files')?.items || []).filter(i => !!i.path && i.lastTouch == null);

/** The prompt after the automatic steps, before any choice. */
export function baseTokens(record: RecoveryRecord): number {
    const sent = record.attempts.length ? record.attempts[record.attempts.length - 1].tokens : 0;
    return Math.max(0, sent - record.steps.reduce((n, s) => n + (s.savedTokens || 0), 0));
}

export function initialChoices(record: RecoveryRecord): RecoveryChoices {
    const auto = option(record, 'remove_auto_files');
    const mute = option(record, 'mute_turns');
    return {
        removeAutoFiles: !!auto && auto.preselected && auto.items.length > 0,
        removeFiles: [],
        muteTurns: (mute?.items || []).filter(i => i.preselected && typeof i.turn === 'number')
            .map(i => i.turn as number),
    };
}

export interface Projection {
    resume: number; handoff: number; resumeFits: boolean; handoffFits: boolean;
    fit: number; filesCarried: number;
}

export function projectChoices(record: RecoveryRecord, c: RecoveryChoices): Projection {
    const auto = option(record, 'remove_auto_files');
    const selected = option(record, 'remove_selected_files');
    const mute = option(record, 'mute_turns');
    const sum = (items: RecoveryItem[]) => items.reduce((n, i) => n + (i.tokens || 0), 0);
    const autoTokens = sum(auto?.items || []);
    const dropped = (selected?.items || []).filter(i => i.path && c.removeFiles.includes(i.path));
    const muted = (mute?.items || []).filter(i => typeof i.turn === 'number' && c.muteTurns.includes(i.turn));
    const fit = record.fitTokens ?? Math.floor(0.95 * record.limit);
    const resume = Math.max(0,
        baseTokens(record) - (c.removeAutoFiles ? autoTokens : 0) - sum(dropped) - sum(muted));
    const h = record.destinations.handoff;
    const handoff = (h?.projectedWithNoFiles ?? 0)
        + Math.max(0, record.breakdown.filesSelected - sum(dropped))
        + (c.removeAutoFiles ? 0 : record.breakdown.filesAuto);
    return {
        resume, handoff, fit,
        resumeFits: resume <= fit,
        handoffFits: !!h && handoff <= fit,
        filesCarried: (selected?.items.length || 0) - dropped.length
            + (c.removeAutoFiles ? 0 : (auto?.items.length || 0)),
    };
}

export type Destination = 'resume' | 'handoff';

/** The destination to recommend for the boxes as they stand now.  The
 *  server's recommendation was priced on its preselected boxes; once a box
 *  changes (or a preselected turn cannot be placed here) it can name a
 *  destination that no longer fits.  Same rules, same order as
 *  overflow_recovery._card: nothing when one message is most of the
 *  prompt; resuming whenever it fits; a continuation when it fits and
 *  files are not the spender (it carries them); otherwise nothing. */
export function liveRecommendation(record: RecoveryRecord, p: Projection): Destination | null {
    const dominant = record.breakdown.dominant;
    if (dominant === 'one_message') return null;
    if (p.resumeFits) return 'resume';
    if (p.handoffFits && dominant !== 'files_selected' && dominant !== 'files_auto') return 'handoff';
    return null;
}

/** What to say when the live recommendation differs from the server's. */
export function recommendationNote(record: RecoveryRecord, p: Projection, live: Destination | null): string {
    const here = `resuming here would be ${pctOf(p.resume, record.limit)}%`;
    const there = `a new conversation would start at ${pctOf(p.handoff, record.limit)}%`;
    if (live === 'resume') return `With these choices ${here}.`;
    if (live === 'handoff') return `With these choices ${here}, which does not fit; ${there}.`;
    return `With these choices ${here} and ${there}. Neither is recommended; remove more above.`;
}

export const fmtTokens = (n: number): string => `${Math.round(n / 1000).toLocaleString('en-US')}k`;
export const pctOf = (n: number, limit: number): number => (limit > 0 ? Math.round((100 * n) / limit) : 0);

// ── turns ───────────────────────────────────────────────────────────────

/** Message indices of each turn, in order.  A turn starts at a human
 *  message, or at posts directly before one (the server folds those into
 *  it).  Muted messages are not sent and belong to no turn. */
export function turnRanges(messages: ReadonlyArray<Message>): number[][] {
    const ranges: number[][] = [];
    let prevUser = false;
    messages.forEach((m, i) => {
        if (!m || m.muted) return;
        const role = m.role as string;
        const user = role === 'human' || role === 'peer';
        if (user && !prevUser) ranges.push([]);
        if (ranges.length) ranges[ranges.length - 1].push(i);
        prevUser = user;
    });
    return ranges;
}

const opening = (text: unknown): string =>
    String(text ?? '').replace(/^(\s*<[^>]*>\s*)+/, '').replace(/\s+/g, ' ').trim();

/** The messages the given turn numbers stand for.  Trusted by number only
 *  when this client counts as many turns as the record did; otherwise a
 *  turn is found by how it opens, and reported unresolved when that is not
 *  unique.  The last turn is the one being recovered and is never offered. */
export function messageIndicesForTurns(
    messages: ReadonlyArray<Message>, record: RecoveryRecord, turns: ReadonlyArray<number>,
): { indices: number[]; unresolved: number[] } {
    const ranges = turnRanges(messages);
    const offered = ranges.slice(0, -1);
    const exact = record.turnCount === ranges.length;
    const items = option(record, 'mute_turns')?.items || [];
    const indices: number[] = [];
    const unresolved: number[] = [];
    for (const turn of turns) {
        let range: number[] | undefined;
        if (exact) {
            range = offered[turn - 1];
        } else {
            const start = opening(items.find(i => i.turn === turn)?.preview).slice(0, 40);
            const hits = start
                ? offered.filter(r => opening(messages[r[0]]?.content).startsWith(start)) : [];
            if (hits.length === 1) range = hits[0];
        }
        if (range) indices.push(...range); else unresolved.push(turn);
    }
    return { indices, unresolved };
}
