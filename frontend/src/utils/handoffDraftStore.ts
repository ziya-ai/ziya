/**
 * handoffDraftStore — the state of "Ask the model to draft it", per
 * conversation (design/conversation-handoff.md, "Who drafts").
 *
 * The drawer is mounted once (HandoffDrawerHost) and switched by prop, so a
 * request started for conversation A must be shown for A only, and A's
 * result must never land in B's editor.  The outcome must also outlive the
 * toast and the drawer being closed: a user who looks away during a
 * minutes-long draft needs to find what happened when they come back.
 *
 * The store also owns the watchdog inputs.  Nothing else bounds the request:
 * the browser may hold the POST in its connection queue (six per origin),
 * the server keeps the socket alive with keepalives through any wait, and a
 * provider can stall.  `watchdogVerdict` says when to give up.
 */
import { useSyncExternalStore } from 'react';

export type DraftPhase = 'connecting' | 'thinking' | 'writing' | 'verifying';
export type AbortReason = 'cancel' | 'stall' | 'timeout';

export interface DraftRequest {
    phase: DraftPhase;
    startedAt: number;
    /** When the response headers arrived; null while the browser holds the request. */
    responseAt: number | null;
    lastFrameAt: number | null;
    lastTool: string | null;
    controller: AbortController | null;
    abortReason: AbortReason | null;
}

export interface DraftOutcome {
    kind: 'success' | 'no_draft' | 'error' | 'cancelled' | 'timeout' | 'drafter';
    text: string;
    at: number;
}

export interface HandoffDraftState {
    request?: DraftRequest;
    outcome?: DraftOutcome;
}

export const DEFAULT_LIMITS = {
    /** No frame for this long: the request is abandoned as stalled. */
    stallMs: 120_000,
    /** Whole request, whatever is still arriving. */
    maxMs: 15 * 60_000,
    /** No response headers after this: the browser has not sent it. */
    queuedAfterMs: 15_000,
};

const PHASE_ORDER: DraftPhase[] = ['connecting', 'thinking', 'writing', 'verifying'];
const EMIT_EVERY_MS = 1000;

const states = new Map<string, HandoffDraftState>();
const listeners = new Set<() => void>();
const lastEmit = new Map<string, number>();
const emit = () => listeners.forEach(l => l());

function put(id: string, next: HandoffDraftState, now: number, force: boolean): void {
    states.set(id, next);
    if (force || now - (lastEmit.get(id) ?? 0) >= EMIT_EVERY_MS) {
        lastEmit.set(id, now);
        emit();
    }
}

export function getDraft(id: string | null | undefined): HandoffDraftState | undefined {
    return id ? states.get(id) : undefined;
}

export function useHandoffDraft(id: string | null | undefined): HandoffDraftState | undefined {
    const snap = () => (id ? states.get(id) : undefined);
    return useSyncExternalStore(
        (l: () => void) => { listeners.add(l); return () => { listeners.delete(l); }; }, snap, snap);
}

/** Start a request for `id`.  Idempotent: a request already running is kept.
 *  The previous outcome is cleared. */
export function beginDraft(id: string, now: number = Date.now()): void {
    const cur = states.get(id);
    if (cur?.request) return;
    put(id, {
        request: {
            phase: 'connecting', startedAt: now, responseAt: null, lastFrameAt: null,
            lastTool: null, controller: null, abortReason: null,
        },
    }, now, true);
}

function patchRequest(id: string, patch: Partial<DraftRequest>, now: number, force: boolean): void {
    const cur = states.get(id);
    if (!cur?.request) return;
    put(id, { ...cur, request: { ...cur.request, ...patch } }, now, force);
}

export function setDraftController(id: string, controller: AbortController): void {
    patchRequest(id, { controller }, Date.now(), false);
}

export function noteResponse(id: string, now: number = Date.now()): void {
    patchRequest(id, { responseAt: now, lastFrameAt: now }, now, true);
}

const isHandoffWrite = (name: unknown) => /(^|_)handoff_write$/.test(String(name ?? ''));

/** The phase a frame of the background turn's stream implies, or null. */
export function phaseFromFrame(evt: any): DraftPhase | null {
    if (!evt || typeof evt !== 'object') return null;
    if (evt.tool_start && typeof evt.tool_start === 'object') {
        return isHandoffWrite(evt.tool_start.tool_name) ? 'writing' : 'thinking';
    }
    if (evt.tool_result && typeof evt.tool_result === 'object') {
        return isHandoffWrite(evt.tool_result.tool_name) ? 'verifying' : 'thinking';
    }
    if (typeof evt.content === 'string' || evt.processing_state) return 'thinking';
    return null;
}

/** Record a frame: activity, and the phase when it advances. */
export function noteFrame(id: string, evt: any, now: number = Date.now()): void {
    const cur = states.get(id);
    if (!cur?.request) return;
    const req = cur.request;
    const next = phaseFromFrame(evt);
    const phase = next && PHASE_ORDER.indexOf(next) > PHASE_ORDER.indexOf(req.phase) ? next : req.phase;
    const toolName = evt?.tool_start?.tool_name;
    const lastTool = typeof toolName === 'string' && toolName ? toolName : req.lastTool;
    const changed = phase !== req.phase || lastTool !== req.lastTool;
    patchRequest(id, { phase, lastTool, lastFrameAt: now, responseAt: req.responseAt ?? now }, now, changed);
}

/** Abort the request with a reason the drawer turns into an outcome. */
export function markAbort(id: string, reason: AbortReason): void {
    const cur = states.get(id);
    if (!cur?.request) return;
    patchRequest(id, { abortReason: reason }, Date.now(), true);
    try { cur.request.controller?.abort(); } catch { /* already aborted */ }
}

export function cancelDraft(id: string): void {
    markAbort(id, 'cancel');
}

export function endDraft(id: string, outcome: Omit<DraftOutcome, 'at'>, now: number = Date.now()): void {
    put(id, { outcome: { ...outcome, at: now } }, now, true);
}

export function clearDraftOutcome(id: string): void {
    const cur = states.get(id);
    if (!cur) return;
    if (cur.request) put(id, { request: cur.request }, Date.now(), true);
    else { states.delete(id); emit(); }
}

/** 'stall' | 'timeout' when the request should be abandoned, else null. */
export function watchdogVerdict(
    req: DraftRequest, now: number, limits = DEFAULT_LIMITS,
): AbortReason | null {
    if (now - req.startedAt > limits.maxMs) return 'timeout';
    const last = req.lastFrameAt ?? req.responseAt ?? req.startedAt;
    if (now - last > limits.stallMs) return 'stall';
    return null;
}

const secs = (ms: number) => Math.max(0, Math.round(ms / 1000));

/** One line for the drawer's progress row. */
export function describePhase(req: DraftRequest, now: number, limits = DEFAULT_LIMITS): string {
    if (req.responseAt == null) {
        const waited = now - req.startedAt;
        if (waited > limits.queuedAfterMs) {
            return `The request has not been sent after ${secs(waited)} s: the browser is holding it `
                + 'behind other open streams (every tab of this browser shares six connections). '
                + 'Closing other Ziya tabs frees one; Cancel gives up.';
        }
        return 'Sending the request…';
    }
    if (req.lastFrameAt == null || req.lastFrameAt === req.responseAt) return 'Waiting for the model…';
    const ago = `${secs(now - req.lastFrameAt)} s ago`;
    switch (req.phase) {
        case 'writing':
            return `Calling handoff_write… (last activity ${ago})`;
        case 'verifying':
            return 'handoff_write returned; verifying the draft was saved…';
        default:
            return req.lastTool
                ? `Reading the conversation (${req.lastTool})… last activity ${ago}`
                : `Reading the conversation… last activity ${ago}`;
    }
}

/** Bound a promise; `fallback` is returned (or thrown, if an Error) on time out. */
export function withTimeout<T>(p: Promise<T>, ms: number, fallback: T | Error): Promise<T> {
    return new Promise<T>((resolve, reject) => {
        const t = setTimeout(() => (fallback instanceof Error ? reject(fallback) : resolve(fallback)), ms);
        p.then(v => { clearTimeout(t); resolve(v); }, e => { clearTimeout(t); reject(e); });
    });
}

export function _resetHandoffDraftStoreForTests(): void {
    states.clear();
    lastEmit.clear();
    listeners.clear();
}
