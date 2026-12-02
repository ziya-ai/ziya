/**
 * utils/contextRecoveryHold.ts: the turn-held state behind the recovery
 * card shown under a live response (design/context-overflow-recovery.md,
 * step 4).  Fed by the `context_recovery` stream frame.
 */
import { fileHeavy } from './contextRecoveryFixture';
import {
    answerRecoveryHold, applyRecoveryHoldEvent, clearRecoveryHold, getRecoveryHold,
    refreshRecoveryHold,
} from '../contextRecoveryHold';

describe('recovery hold store', () => {
    it('an opened frame sets the hold; closed, or the stream ending, clears it', () => {
        applyRecoveryHoldEvent('c1', { type: 'context_recovery', state: 'opened', hold_id: 'h1', recovery: fileHeavy() });
        expect(getRecoveryHold('c1')?.holdId).toBe('h1');
        expect(getRecoveryHold('c2')).toBeUndefined();
        // A close for another hold leaves this one.
        applyRecoveryHoldEvent('c1', { type: 'context_recovery', state: 'closed', hold_id: 'other' });
        expect(getRecoveryHold('c1')?.holdId).toBe('h1');
        applyRecoveryHoldEvent('c1', { type: 'context_recovery', state: 'closed', hold_id: 'h1' });
        expect(getRecoveryHold('c1')).toBeUndefined();
        applyRecoveryHoldEvent('c1', { type: 'context_recovery', state: 'opened', hold_id: 'h2', recovery: fileHeavy() });
        clearRecoveryHold('c1');
        expect(getRecoveryHold('c1')).toBeUndefined();
    });

    it('a frame without a usable record sets nothing', () => {
        applyRecoveryHoldEvent('c1', { type: 'context_recovery', state: 'opened', hold_id: 'h1', recovery: { no: 1 } });
        expect(getRecoveryHold('c1')).toBeUndefined();
    });

    it('the answer is posted to the hold, and a refusal rejects', async () => {
        const fetchMock = jest.fn().mockResolvedValue({ ok: true, json: async () => ({ action: 'resume' }) });
        (global as any).fetch = fetchMock;
        await answerRecoveryHold('h 1', { action: 'resume', muteTurns: [2], removeFiles: ['a.py'], removeAutoFiles: true });
        const [url, init] = fetchMock.mock.calls[0];
        expect(url).toBe('/api/context-recovery/h%201');
        expect(init.method).toBe('POST');
        expect(JSON.parse(init.body)).toEqual(
            { action: 'resume', muteTurns: [2], removeFiles: ['a.py'], removeAutoFiles: true });
        fetchMock.mockResolvedValue({ ok: false, status: 409 });
        await expect(answerRecoveryHold('h1', { action: 'dismiss' })).rejects.toThrow('409');
    });

    it('a reload asks the server for the open hold and shows the card again', async () => {
        // The stream frame is gone with the page; GET /open brings it back.
        const fetchMock = jest.fn().mockResolvedValue({
            ok: true, json: async () => ({ hold: { hold_id: 'h9', conversation_id: 'c3', recovery: fileHeavy() } }),
        });
        (global as any).fetch = fetchMock;
        await refreshRecoveryHold('c3');
        expect(fetchMock.mock.calls[0][0]).toBe('/api/context-recovery/open?conversation_id=c3');
        expect(getRecoveryHold('c3')?.holdId).toBe('h9');
        // Nothing open: a stale local hold is cleared.
        fetchMock.mockResolvedValue({ ok: true, json: async () => ({ hold: null }) });
        await refreshRecoveryHold('c3');
        expect(getRecoveryHold('c3')).toBeUndefined();
        // A failed request changes nothing and does not throw.
        applyRecoveryHoldEvent('c3', { type: 'context_recovery', state: 'opened', hold_id: 'h1', recovery: fileHeavy() });
        fetchMock.mockRejectedValue(new Error('offline'));
        await refreshRecoveryHold('c3');
        expect(getRecoveryHold('c3')?.holdId).toBe('h1');
    });
});
