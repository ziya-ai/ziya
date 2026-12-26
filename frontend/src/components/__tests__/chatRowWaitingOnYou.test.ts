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

/**
 * Reported 2026-12-24: git and file_write approval prompts still read
 * "Processing…".  The frames reach only the tab that streams the turn; a
 * second window mirrors the stream over BroadcastChannel, which carries no
 * consent frames.  The running-turn poll every visible tab already makes
 * carries the relay's hold reasons, so it is the second source.
 *
 * Hops: consent_gate hold reason -> /api/chat/turns/active status ->
 * ACTIVE_CHAT_TURNS_EVENT (ChatTurnReattachWatcher) -> store -> lookup.
 */
describe('the consent wait lookup, from the running-turn poll', () => {
    // eslint-disable-next-line @typescript-eslint/no-var-requires
    const { ACTIVE_CHAT_TURNS_EVENT } = require('../../utils/chatTurnReattach');
    const lookupNow = () => consentWait.getConsentWaitLookup() as (id?: string | null) => boolean;
    const poll = (statuses: any) =>
        window.dispatchEvent(new CustomEvent(ACTIVE_CHAT_TURNS_EVENT, { detail: { statuses } }));
    const turn = (id: string, reasons: string[]) =>
        ({ conversation_id: id, turn_id: `t-${id}`, active: true, held: reasons.length > 0, hold_reasons: reasons });
    beforeEach(() => consentWait._resetConsentWaitForTests());

    it('a tab that never saw the frame learns of the wait, and of its end', () => {
        const before = lookupNow();
        poll([turn('m1', ['tool:tu_1', 'consent:r1']), turn('m2', ['tool:tu_2']), turn('m3', [])]);
        expect(lookupNow()).not.toBe(before);          // the list re-renders
        expect(lookupNow()('m1')).toBe(true);
        expect(lookupNow()('m2')).toBe(false);         // a tool running is not a wait
        expect(lookupNow()('m3')).toBe(false);
        const during = lookupNow();
        poll([turn('m1', ['consent:r1', 'tool:tu_1'])]);
        expect(lookupNow()).toBe(during);              // same membership: no re-render
        poll([turn('m1', ['tool:tu_1'])]);             // answered
        expect(lookupNow()('m1')).toBe(false);
    });

    it('a poll does not end a wait the stream frame opened, and the two do not double count', () => {
        document.dispatchEvent(new CustomEvent(CONSENT_OPENED_EVENT,
            { detail: { request_id: 'r1', conversation_id: 'o1' } }));
        poll([turn('o1', ['tool:tu_1'])]);             // taken before the hold was set
        expect(lookupNow()('o1')).toBe(true);
        poll([turn('o1', ['consent:r1'])]);
        document.dispatchEvent(new CustomEvent(CONSENT_ANSWERED_EVENT, { detail: { request_id: 'r1' } }));
        expect(lookupNow()('o1')).toBe(true);          // until the poll agrees
        poll([turn('o1', [])]);
        expect(lookupNow()('o1')).toBe(false);
    });

    it('ignores a malformed poll', () => {
        poll([turn('k1', ['consent:r1'])]);
        const held = lookupNow();
        poll(undefined);
        poll([null, { conversation_id: 'k2' }, { hold_reasons: ['consent:x'] }, turn('k1', ['consent:r1'])]);
        expect(lookupNow()).toBe(held);
        expect(lookupNow()('k2')).toBe(false);
    });

    it('uses the prefix the consent gate sets, and the watcher publishes the statuses it reads', () => {
        const root = path.join(__dirname, '..', '..', '..', '..');
        const gate = fs.readFileSync(path.join(root, 'app', 'utils', 'consent_gate.py'), 'utf8');
        const prefix = gate.match(/^_HOLD_PREFIX = "([^"]+)"/m);
        expect(prefix).not.toBeNull();
        expect(consentWait.CONSENT_HOLD_PREFIX).toBe(prefix![1]);
        expect(gate).toContain('hold_reason = _HOLD_PREFIX + request_id');
        const relay = fs.readFileSync(path.join(root, 'app', 'agents', 'chat_turn_relay.py'), 'utf8');
        expect(relay).toContain('"hold_reasons": sorted(self.holds)');
        const watcher = fs.readFileSync(path.join(__dirname, '..', 'ChatTurnReattachWatcher.tsx'), 'utf8');
        expect(watcher).toContain(
            'window.dispatchEvent(new CustomEvent(ACTIVE_CHAT_TURNS_EVENT, { detail: { statuses } }))');
    });
});

describe('a collapsed folder', () => {
    const conv = (id: string) => ({ id: `conv-${id}`, conversation: { id } });
    const folder = { id: 'f', folder: { id: 'f' }, children: [conv('a'), conv('b'), conv('c'), conv('d')] };

    it('counts a held descendant as waiting, one awaiting its diffs as waiting too, and neither as processing or finished', () => {
        const r = rollUpFolderStatus(folder, {
            streamingIds: new Set(['a', 'b', 'd']), runStatusCounts: {},
            isWaitingOnUser: (id: string) => id === 'b' || id === 'c',
            isAwaitingApply: (id: string) => id === 'd',
        })!;
        // 'c' is in the lookup but not streaming: a stale entry shows nothing.
        expect([r.processing, r.waiting, r.unread]).toEqual([1, 2, 0]);
        expect(r.waitingBy).toEqual({ consent: 0, context: 1, apply: 1, question: 0 });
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

    // 2026-12-24: one vocabulary (components/WaitingOnYou.tsx).  The amber
    // mark is always drawn, in the left column where the checks are scanned;
    // the words only where the title leaves room.
    it('a row has one waiting reason, drawn as one left mark, with no unread mark beside it', () => {
        const reason = src.match(/const waitReason: WaitReason \| null = ([^;]*);/);
        expect(reason).not.toBeNull();
        for (const part of ["awaitingApply ? 'apply'", "awaitingRecovery ? 'context'",
            "awaitingConsent ? 'consent'", "askCount > 0 ? 'question'"]) {
            expect(reason![1]).toContain(part);
        }
        expect(src).toContain('const heldForUser = waitReason !== null;');
        for (const id of ['chat-row-unread', 'chat-row-unread-warning', 'chat-row-unread-error', 'chat-row-unread-posted']) {
            const at = src.indexOf(`data-testid="${id}"`);
            expect(at).toBeGreaterThan(-1);
            expect(src.slice(src.lastIndexOf('{unreadMark ===', at), at)).toContain('!heldForUser');
        }
        const mark = src.indexOf('testId="chat-row-waiting-on-you"');
        expect(mark).toBeGreaterThan(-1);
        expect(src.indexOf('testId="chat-row-waiting-on-you"', mark + 1)).toBe(-1);
        const tag = src.lastIndexOf('<WaitingMark', mark);
        expect(src.slice(tag, mark)).toContain('reason={waitReason}');
        expect(src.slice(src.lastIndexOf('{waitReason && (', mark), tag).trim()).toBe('{waitReason && (');
        // Left column: before the unread check and before the title.
        expect(mark).toBeLessThan(src.indexOf('data-testid="chat-row-unread"'));
        expect(mark).toBeLessThan(src.indexOf('<Box sx={roomyWrapSx('));
    });

    it('the words share the title box, so they are dropped before the title is cut', () => {
        expect(src).toContain('const chipCount = waitReason ? 1 : folderWaiting;');
        const wrap = src.indexOf('<Box sx={roomyWrapSx(chipCount > 0)}>');
        expect(wrap).toBeGreaterThan(-1);
        const chip = src.indexOf('<WaitingChip', wrap);
        expect(chip).toBeGreaterThan(wrap);
        const block = src.slice(wrap, src.indexOf('</Box>', chip));
        expect(block).toContain('roomyTitleSx(chipCount > 0)');
        expect(block).toContain('{labelText}');
        expect(block).toContain('{chipCount > 0 && (');
        // Only the title and the chip: anything else in the box would wrap away with it.
        expect(block).not.toContain('RunStatusGears');
        expect(block).not.toContain('isStreaming');
        // The Processing spinner stays in the trailing slot.
        expect(src.indexOf('{isStreaming && (', chip)).toBeGreaterThan(chip);
        // The chip beside the title is no longer hand-drawn here.
        expect(src).not.toContain("'Waiting on you'");
        expect(src).not.toContain('<PauseIcon');
    });

    it('a task question uses the same mark and chip, not the gear cluster chip', () => {
        expect(src).toMatch(/const askCount = [^;]*statusClusters\(taskBindings\)[^;]*clustersFromCounts\(taskStatusCounts\)[^;]*'awaiting_input'[^;]*;/);
        expect(src).toContain('<RunStatusGears bindings={taskBindings} compact={compact} omit={ASK_STATUSES} />');
        expect(src).toContain('<RunStatusGears counts={taskStatusCounts} compact={compact} omit={ASK_STATUSES} />');
    });

    it('feeds the folder rollup the same lookups and draws a mark per reason, left of the folder name', () => {
        const compute = src.match(/const folderRollup = ([^;]*);/)![1];
        expect(compute).toMatch(/isWaitingOnUser:/);
        expect(compute).toContain('isAwaitingRecovery(id)');
        expect(compute).toContain('isAwaitingConsent(id)');
        expect(compute).toMatch(/^\s*isAwaitingConsent,$/m);
        expect(compute).toMatch(/\bisAwaitingApply\b/);
        expect(src).toContain('const folderWaiting = isFolder && !isExpanded && folderRollup ? folderRollup.waiting : 0;');
        const start = src.indexOf('{isFolder && !isExpanded && folderRollup && (');
        const render = src.slice(start, src.indexOf('folderBadge({', start));
        // Between the folder icon and the name (2026-12-24), never in the
        // trailing rollup: after the row's own mark, before the title box.
        const marks = src.indexOf('testId="folder-rollup-waiting"');
        expect(marks).toBeGreaterThan(-1);
        expect(src.indexOf('testId="folder-rollup-waiting"', marks + 1)).toBe(-1);
        expect(marks).toBeGreaterThan(src.indexOf('<FolderIcon color="primary"'));
        expect(marks).toBeGreaterThan(src.indexOf('testId="chat-row-waiting-on-you"'));
        expect(marks).toBeLessThan(src.indexOf('<Box sx={roomyWrapSx('));
        const tag = src.slice(src.lastIndexOf('{isFolder && !isExpanded && folderRollup && WAIT_REASONS.map(', marks), marks);
        expect(tag).toContain('folderRollup.waitingBy[r] > 0 && (');
        expect(tag).toContain('count={folderRollup.waitingBy[r]}');
        expect(render).not.toContain('WaitingMark');
        expect(render).not.toContain('waitingBy');
        expect(render).toContain('<RunStatusGears counts={folderRollup.counts} compact omit={ASK_STATUSES} />');
    });
});
