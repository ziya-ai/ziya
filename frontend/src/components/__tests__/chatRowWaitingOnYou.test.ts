/**
 * @jest-environment jsdom
 *
 * A turn that has stopped for the user must not read as "Processing…" in
 * the chat list.
 *
 * Reported 2026-12-01: a turn held on the context recovery card ("this
 * turn did not fit in the model's context window") kept the blue spinner
 * for the whole hold, up to 30 minutes; so did a turn waiting on a tool
 * approval; and a collapsed folder spun for a conversation that was only
 * waiting for its diffs to be applied.
 *
 * Hops, in order:
 *   stream frame -> store (contextRecoveryHold / consentWaitStore / diffWaitStore)
 *   -> lookup -> MUIChatHistory row (chip in place of the spinner)
 *   -> collapsed folder rollup.
 *
 * The stores and the rollup are driven for real.  MUIChatHistory is read as
 * source, as chatTreeFolderStatusRollup.test.ts does: rendering it in jest
 * is impractical.
 *
 * Fails until the consentWaitStore.ts, chatTreeFolderBadge.ts and
 * MUIChatHistory.tsx diffs of 2026-12-01 are applied.
 */
import * as fs from 'fs';
import * as path from 'path';
import * as holdStore from '../../utils/contextRecoveryHold';
import { rollUpFolderStatus } from '../../utils/chatTreeFolderBadge';
import { CONSENT_ANSWERED_EVENT, CONSENT_OPENED_EVENT } from '../../utils/consentStore';
import { fileHeavy } from '../../utils/__tests__/contextRecoveryFixture';

// eslint-disable-next-line @typescript-eslint/no-var-requires
const consentWait = require('../../utils/consentWaitStore');

const src = fs.readFileSync(path.join(__dirname, '..', 'MUIChatHistory.tsx'), 'utf8');
const opened = (holdId: string) =>
    ({ type: 'context_recovery', state: 'opened', hold_id: holdId, recovery: fileHeavy() });

describe('the context-recovery hold lookup', () => {
    const lookupNow = () => holdStore.getRecoveryHoldLookup();

    it('answers per conversation and changes identity when a hold starts or ends', () => {
        const before = lookupNow();
        expect(before('w1')).toBe(false);
        holdStore.applyRecoveryHoldEvent('w1', opened('h1'));
        const during = lookupNow();
        expect(during).not.toBe(before);            // a subscribed list re-renders
        expect(during('w1')).toBe(true);
        expect(during('w2')).toBe(false);
        expect(during(null)).toBe(false);
        holdStore.applyRecoveryHoldEvent('w1', { type: 'context_recovery', state: 'closed', hold_id: 'h1' });
        expect(lookupNow()).not.toBe(during);
        expect(lookupNow()('w1')).toBe(false);
    });

    it('follows every way a hold ends: clear, and the server saying none is open', async () => {
        holdStore.applyRecoveryHoldEvent('w3', opened('h3'));
        expect(lookupNow()('w3')).toBe(true);
        holdStore.clearRecoveryHold('w3');
        expect(lookupNow()('w3')).toBe(false);

        holdStore.applyRecoveryHoldEvent('w4', opened('h4'));
        (global as any).fetch = jest.fn().mockResolvedValue({ ok: true, json: async () => ({ hold: null }) });
        await holdStore.refreshRecoveryHold('w4');
        expect(lookupNow()('w4')).toBe(false);
        // And the reverse: a reload learns of the hold from the server.
        (global as any).fetch = jest.fn().mockResolvedValue({
            ok: true, json: async () => ({ hold: { hold_id: 'h5', recovery: fileHeavy() } }),
        });
        await holdStore.refreshRecoveryHold('w5');
        expect(lookupNow()('w5')).toBe(true);
        holdStore.clearRecoveryHold('w5');
    });
});

describe('the consent wait lookup', () => {
    const lookupNow = () => consentWait.getConsentWaitLookup() as (id?: string | null) => boolean;
    const fire = (name: string, detail: any) => document.dispatchEvent(new CustomEvent(name, { detail }));
    beforeEach(() => consentWait._resetConsentWaitForTests());

    it('is fed by the events chatApi dispatches, and an answer ends the wait', () => {
        const before = lookupNow();
        fire(CONSENT_OPENED_EVENT, { request_id: 'r1', conversation_id: 'c1' });
        expect(lookupNow()).not.toBe(before);
        expect(lookupNow()('c1')).toBe(true);
        expect(lookupNow()('c2')).toBe(false);
        // The answered frame names the request; the conversation is found from it.
        fire(CONSENT_ANSWERED_EVENT, { request_id: 'r1', decision: 'reject' });
        expect(lookupNow()('c1')).toBe(false);
    });

    it('waits until the last open request of a conversation is answered', () => {
        consentWait.noteConsentOpened({ request_id: 'r1', conversation_id: 'c1' });
        const one = lookupNow();
        consentWait.noteConsentOpened({ request_id: 'r2', conversation_id: 'c1' });
        expect(lookupNow()).toBe(one);              // membership unchanged: no re-render
        consentWait.noteConsentAnswered({ request_id: 'r1' });
        expect(lookupNow()('c1')).toBe(true);
        consentWait.noteConsentAnswered({ request_id: 'r2' });
        expect(lookupNow()('c1')).toBe(false);
    });

    it('ignores malformed events and an answer for an unknown request', () => {
        const before = lookupNow();
        consentWait.noteConsentOpened({ request_id: 'r1' });
        consentWait.noteConsentOpened(null);
        consentWait.noteConsentAnswered({ request_id: 'nope' });
        expect(lookupNow()).toBe(before);
        consentWait.noteConsentOpened({ request_id: 'r1', owner_id: 'c9' });   // /api/consent record shape
        expect(lookupNow()('c9')).toBe(true);
        consentWait.clearConsentWait('c9');
        expect(lookupNow()('c9')).toBe(false);
    });
});

describe('a collapsed folder', () => {
    const conv = (id: string) => ({ id: `conv-${id}`, conversation: { id } });
    const folder = { id: 'f', folder: { id: 'f' }, children: [conv('a'), conv('b'), conv('c'), conv('d')] };

    it('counts a held descendant as waiting, one awaiting its diffs as a finished response, and neither as processing', () => {
        const r = rollUpFolderStatus(folder, {
            streamingIds: new Set(['a', 'b', 'd']), runStatusCounts: {},
            isWaitingOnUser: (id: string) => id === 'b' || id === 'c',
            isAwaitingApply: (id: string) => id === 'd',
        })!;
        // 'c' is in the lookup but not streaming: a stale entry shows nothing.
        expect([r.processing, r.waiting, r.unread]).toEqual([1, 1, 1]);
    });

    it('with only a held descendant still has something to show', () => {
        const r = rollUpFolderStatus(folder, {
            streamingIds: new Set(['b']), runStatusCounts: {}, isWaitingOnUser: () => true,
        });
        expect(r).not.toBeNull();
        expect([r!.processing, r!.waiting]).toEqual([0, 1]);
    });

    it('without the predicates behaves as before', () => {
        const r = rollUpFolderStatus(folder, { streamingIds: new Set(['b']), runStatusCounts: {} })!;
        expect([r.processing, r.waiting, r.unread]).toEqual([1, 0, 0]);
    });
});

describe('MUIChatHistory (seam)', () => {
    it('subscribes to both lookups', () => {
        expect(src).toMatch(/import \{[^}]*useRecoveryHoldLookup[^}]*\} from '\.\.\/utils\/contextRecoveryHold'/);
        expect(src).toMatch(/import \{[^}]*useConsentWaitLookup[^}]*\} from '\.\.\/utils\/consentWaitStore'/);
        expect(src).toContain('const isAwaitingRecovery = useRecoveryHoldLookup();');
        expect(src).toContain('const isAwaitingConsent = useConsentWaitLookup();');
    });

    it('a row is waiting only while its stream is live, and then it is not "streaming"', () => {
        for (const [name, call] of [['rowAwaitingRecovery', 'isAwaitingRecovery(convId)'],
            ['rowAwaitingConsent', 'isAwaitingConsent(convId)']]) {
            const decl = src.match(new RegExp(`const ${name} = ([^;]*);`));
            expect(decl).not.toBeNull();
            expect(decl![1]).toContain('isStreamingConv');
            expect(decl![1]).toContain(call);
        }
        const streaming = src.match(/isStreaming=\{([^}]*)\}/)![1];
        ['isStreamingConv', '!rowAwaitingApply', '!rowAwaitingRecovery', '!rowAwaitingConsent']
            .forEach(part => expect(streaming).toContain(part));
        expect(src).toContain('awaitingRecovery={rowAwaitingRecovery}');
        expect(src).toContain('awaitingConsent={rowAwaitingConsent}');
    });

    it('draws one chip for both reasons, with its words, ahead of the Processing spinner', () => {
        const chip = src.indexOf('data-testid="chat-row-waiting-on-you"');
        expect(chip).toBeGreaterThan(-1);
        const gate = src.lastIndexOf('{(awaitingRecovery || awaitingConsent) && (', chip);
        expect(gate).toBeGreaterThan(-1);
        const spinner = src.indexOf('{isStreaming && (', chip);
        expect(spinner).toBeGreaterThan(chip);
        const block = src.slice(gate, spinner);
        expect(block).toContain("'Waiting on you'");
        expect(block).toContain('<PauseIcon');
        expect(block).toContain('<VpnKeyIcon');
        expect(block).toContain('RUN_STATUS_FILL.awaiting_input');
        expect(block).toContain('context window');
        expect(block).toContain('waiting for your approval');
        // Static: a spinning glyph is how a user decides to keep waiting.
        expect(block).not.toMatch(/Spinning/);
    });

    it('feeds the folder rollup the same lookups and draws its count', () => {
        const compute = src.match(/const folderRollup = ([^;]*);/)![1];
        expect(compute).toMatch(/isWaitingOnUser:/);
        expect(compute).toContain('isAwaitingRecovery(id)');
        expect(compute).toContain('isAwaitingConsent(id)');
        expect(compute).toMatch(/\bisAwaitingApply\b/);
        const start = src.indexOf('{isFolder && !isExpanded && folderRollup && (');
        const render = src.slice(start, src.indexOf('folderBadge({', start));
        expect(render).toContain('folderRollup.waiting > 0');
        expect(render).toContain('data-testid="folder-rollup-waiting"');
    });
});
