/**
 * utils/handoffDraftStore.ts: the in-flight state of "Ask the model to
 * draft it", keyed by conversation (design/conversation-handoff.md, "Who
 * drafts").  The drawer is mounted once and switched by prop, so a request
 * started for A must be shown for A only; and the outcome must outlive the
 * toast, the drawer being closed, and the user looking away.
 *
 * Also the watchdog that bounds a request nothing else bounds: the browser
 * may hold the POST in its connection queue (six per origin), the server
 * keeps the socket alive with keepalives through any wait, and the provider
 * can stall.  FAILS until the store exists.
 */
import {
    DEFAULT_LIMITS, beginDraft, cancelDraft, clearDraftOutcome, describePhase, endDraft,
    getDraft, noteFrame, noteResponse, phaseFromFrame, setDraftController, watchdogVerdict,
    _resetHandoffDraftStoreForTests,
} from '../handoffDraftStore';

beforeEach(() => _resetHandoffDraftStoreForTests());

describe('request lifecycle', () => {
    it('a request belongs to the conversation it was started for', () => {
        beginDraft('A', 1000);
        expect(getDraft('A')?.request?.phase).toBe('connecting');
        expect(getDraft('B')).toBeUndefined();
    });

    it('beginning twice keeps the first request; a controller can be attached later', () => {
        beginDraft('A', 1000);
        beginDraft('A', 2000);
        expect(getDraft('A')?.request?.startedAt).toBe(1000);
        const c = new AbortController();
        setDraftController('A', c);
        expect(getDraft('A')?.request?.controller).toBe(c);
    });

    it('ending replaces the request with an outcome that persists until cleared', () => {
        beginDraft('A', 1000);
        endDraft('A', { kind: 'no_draft', text: 'the model did not call handoff_write' }, 5000);
        const s = getDraft('A');
        expect(s?.request).toBeUndefined();
        expect(s?.outcome).toEqual({ kind: 'no_draft', text: 'the model did not call handoff_write', at: 5000 });
        // Another conversation's state is untouched; a new request clears the outcome.
        expect(getDraft('B')).toBeUndefined();
        beginDraft('A', 6000);
        expect(getDraft('A')?.outcome).toBeUndefined();
        endDraft('A', { kind: 'success', text: 'written' }, 7000);
        clearDraftOutcome('A');
        expect(getDraft('A')).toBeUndefined();
    });

    it('cancel aborts the controller and records the reason', () => {
        beginDraft('A', 1000);
        const c = new AbortController();
        setDraftController('A', c);
        cancelDraft('A');
        expect(c.signal.aborted).toBe(true);
        expect(getDraft('A')?.request?.abortReason).toBe('cancel');
        // Cancelling with no controller yet still marks the reason.
        beginDraft('B', 1000);
        cancelDraft('B');
        expect(getDraft('B')?.request?.abortReason).toBe('cancel');
    });
});

describe('progress from frames', () => {
    it('maps the frames runBackgroundTurn sees to phases', () => {
        expect(phaseFromFrame({ content: 'Looking at' })).toBe('thinking');
        expect(phaseFromFrame({ processing_state: 'model_thinking' })).toBe('thinking');
        expect(phaseFromFrame({ tool_start: { tool_name: 'handoff_write' } })).toBe('writing');
        expect(phaseFromFrame({ tool_start: { tool_name: 'mcp_handoff_write' } })).toBe('writing');
        expect(phaseFromFrame({ tool_start: { tool_name: 'chat_read' } })).toBe('thinking');
        expect(phaseFromFrame({ tool_result: { tool_name: 'handoff_write', result: '{"ok": true}' } })).toBe('verifying');
        expect(phaseFromFrame({ heartbeat: true })).toBeNull();
        expect(phaseFromFrame({ type: 'stream_end' })).toBeNull();
    });

    it('noteFrame advances the phase, records the tool and the last activity', () => {
        beginDraft('A', 1000);
        noteFrame('A', { content: 'x' }, 1500);
        expect(getDraft('A')?.request).toMatchObject({ phase: 'thinking', lastFrameAt: 1500 });
        noteFrame('A', { tool_start: { tool_name: 'chat_read' } }, 2000);
        expect(getDraft('A')?.request).toMatchObject({ phase: 'thinking', lastTool: 'chat_read' });
        noteFrame('A', { tool_start: { tool_name: 'handoff_write' } }, 2500);
        expect(getDraft('A')?.request).toMatchObject({ phase: 'writing', lastTool: 'handoff_write' });
        noteFrame('A', { tool_result: { tool_name: 'handoff_write', result: '{"ok":true}' } }, 3000);
        expect(getDraft('A')?.request?.phase).toBe('verifying');
        // Content after the write does not regress the phase.
        noteFrame('A', { content: 'Saved.' }, 3500);
        expect(getDraft('A')?.request?.phase).toBe('verifying');
        // A frame for a conversation with no request is ignored.
        noteFrame('B', { content: 'x' }, 1);
        expect(getDraft('B')).toBeUndefined();
    });

    it('describes the phase for the drawer, naming a request the browser has not sent', () => {
        beginDraft('A', 0);
        expect(describePhase(getDraft('A')!.request!, 5_000)).toMatch(/sending the request/i);
        // No response headers after the queued threshold: say so, with the cause.
        expect(describePhase(getDraft('A')!.request!, DEFAULT_LIMITS.queuedAfterMs + 1)).toMatch(/has not been sent|open streams/i);
        noteResponse('A', 20_000);
        expect(describePhase(getDraft('A')!.request!, 21_000)).toMatch(/waiting for the model/i);
        noteFrame('A', { content: 'x' }, 30_000);
        expect(describePhase(getDraft('A')!.request!, 33_000)).toMatch(/reading the conversation.*3 s ago/i);
        noteFrame('A', { tool_start: { tool_name: 'handoff_write' } }, 40_000);
        expect(describePhase(getDraft('A')!.request!, 40_500)).toMatch(/handoff_write/);
    });
});

describe('watchdog', () => {
    it('is quiet while frames flow, calls a stall when they stop, and a timeout past the cap', () => {
        beginDraft('A', 0);
        noteResponse('A', 1_000);
        noteFrame('A', { content: 'x' }, 10_000);
        expect(watchdogVerdict(getDraft('A')!.request!, 10_000 + DEFAULT_LIMITS.stallMs - 1)).toBeNull();
        expect(watchdogVerdict(getDraft('A')!.request!, 10_000 + DEFAULT_LIMITS.stallMs + 1)).toBe('stall');
        noteFrame('A', { content: 'y' }, DEFAULT_LIMITS.maxMs - 1);
        expect(watchdogVerdict(getDraft('A')!.request!, DEFAULT_LIMITS.maxMs + 1)).toBe('timeout');
    });

    it('a request the browser never dispatched is a stall too, measured from its start', () => {
        beginDraft('A', 0);
        expect(watchdogVerdict(getDraft('A')!.request!, DEFAULT_LIMITS.stallMs - 1)).toBeNull();
        expect(watchdogVerdict(getDraft('A')!.request!, DEFAULT_LIMITS.stallMs + 1)).toBe('stall');
    });

    it('the limits are generous enough for a real draft and bounded', () => {
        expect(DEFAULT_LIMITS.stallMs).toBeGreaterThanOrEqual(90_000);
        expect(DEFAULT_LIMITS.maxMs).toBeGreaterThanOrEqual(5 * 60_000);
        expect(DEFAULT_LIMITS.maxMs).toBeLessThanOrEqual(30 * 60_000);
        expect(DEFAULT_LIMITS.queuedAfterMs).toBeLessThan(DEFAULT_LIMITS.stallMs);
    });
});
