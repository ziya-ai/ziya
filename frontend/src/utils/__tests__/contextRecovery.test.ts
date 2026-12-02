/**
 * utils/contextRecovery.ts: the client half of context overflow recovery
 * (design/context-overflow-recovery.md).  The record comes from
 * app/utils/overflow_recovery.plan; these cover what the card computes from
 * it: projections for both destinations as boxes change, and which messages
 * a turn number stands for.
 */
import { fileHeavy } from './contextRecoveryFixture';
import {
    baseTokens, initialChoices, messageIndicesForTurns, projectChoices,
    recoveryMessageContent, stashRecovery, takeRecovery, turnRanges, RETRY_MARKER,
} from '../contextRecovery';

describe('projections', () => {
    it('starts from what the automatic steps left and the preselected boxes', () => {
        const r = fileHeavy();
        expect(baseTokens(r)).toBe(1_020_000);
        const c = initialChoices(r);
        expect(c).toEqual({ removeAutoFiles: true, removeFiles: [], muteTurns: [2] });
        const p = projectChoices(r, c);
        expect(p.resume).toBe(1_020_000 - 310_000 - 40_000);
        expect(p.handoff).toBe(30_000 + 490_000);
        expect(p.resumeFits && p.handoffFits).toBe(true);
    });

    it('a file box moves both destinations; a mute box moves only resuming', () => {
        const r = fileHeavy();
        const base = projectChoices(r, initialChoices(r));
        const file = projectChoices(r, { ...initialChoices(r), removeFiles: ['server.py'] });
        expect(base.resume - file.resume).toBe(142_000);
        expect(base.handoff - file.handoff).toBe(142_000);
        const mute = projectChoices(r, { ...initialChoices(r), muteTurns: [2, 3] });
        expect(base.resume - mute.resume).toBe(20_000);
        expect(mute.handoff).toBe(base.handoff);
    });

    it('nothing checked: resuming does not fit, and handing off carries every file', () => {
        const r = fileHeavy();
        const p = projectChoices(r, { removeAutoFiles: false, removeFiles: [], muteTurns: [] });
        expect(p.resume).toBe(1_020_000);
        expect(p.resumeFits).toBe(false);
        expect(p.handoff).toBe(830_000);
        expect(p.handoffFits).toBe(true);
    });

    it('fits against 95% of the limit when the record names no figure', () => {
        const r = { ...fileHeavy(), fitTokens: undefined };
        expect(projectChoices(r, { removeAutoFiles: false, removeFiles: ['chatApi.ts'], muteTurns: [] }).resumeFits)
            .toBe(false);                                                    // 959k > 950k
        expect(projectChoices(r, { removeAutoFiles: false, removeFiles: ['chatApi.ts'], muteTurns: [3] }).resumeFits)
            .toBe(true);                                                     // 939k
    });
});

const m = (role: string, content: string, muted = false) => ({ role, content, muted } as any);

describe('turns', () => {
    const messages = [
        m('human', 'first question'), m('assistant', 'a1'),
        m('system', 'a local notice', true),
        m('human', 'stack trace here'), m('assistant', 'a2'), m('assistant', 'a2b'),
        m('peer', 'a report'), m('human', 'detour please'), m('assistant', 'a3'),
        m('human', 'the question that overflowed'), m('assistant', 'error card'),
    ];

    it('a turn starts at a human message, or at posts directly before one; muted messages are skipped', () => {
        expect(turnRanges(messages)).toEqual([[0, 1], [3, 4, 5], [6, 7, 8], [9, 10]]);
    });

    it('maps turn numbers to message indices when the counts agree', () => {
        const got = messageIndicesForTurns(messages, fileHeavy(), [2, 3]);
        expect(got.indices).toEqual([3, 4, 5, 6, 7, 8]);
        expect(got.unresolved).toEqual([]);
    });

    it('falls back to the preview when the counts differ, and reports what it cannot place', () => {
        const r = { ...fileHeavy(), turnCount: 9 };
        const got = messageIndicesForTurns(messages, r, [2, 3]);
        expect(got.indices).toEqual([3, 4, 5]);            // "stack trace" is found by its text
        expect(got.unresolved).toEqual([3]);               // "detour" is not how that turn starts
    });

    it('never offers the turn in progress', () => {
        const r = { ...fileHeavy(), turnCount: 4 };
        expect(messageIndicesForTurns(messages, r, [4]).unresolved).toEqual([4]);
    });
});

describe('the record on its way to the transcript', () => {
    it('is taken once, by the conversation it was stashed for', () => {
        stashRecovery('c1', fileHeavy());
        expect(takeRecovery('c2')).toBeNull();
        expect(takeRecovery('c1')?.limit).toBe(1_000_000);
        expect(takeRecovery('c1')).toBeNull();
        stashRecovery('c1', { not: 'a record' } as any);
        expect(takeRecovery('c1')).toBeNull();
    });

    it('the message text carries the marker the retry handler strips by', () => {
        const text = recoveryMessageContent();
        expect(text).toContain(RETRY_MARKER);
        expect(RETRY_MARKER).toBe('context-error-retry-button');
        expect(text).not.toMatch(/<(div|button|script)/);
    });
});
