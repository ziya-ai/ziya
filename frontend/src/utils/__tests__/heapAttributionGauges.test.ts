/**
 * @jest-environment jsdom
 *
 * Gauges for the heap the `chat` gauge did not account for.  The death of
 * 2026-12-25 (tab my00pv0u, build main.292eed1a.js) had 3.6 GB of JS heap
 * while message and stream text were 0.2 GB: what the sendPayload calls in
 * flight hold, message payloads besides `content`, conversation metadata,
 * thinking blocks and the shell cache were not measured.
 *
 * DIRECTION: against the unpatched code utils/turnFlightGauge.ts does not
 * exist, chatGaugeValues returns none of metaKB / msgExtraKB / partsKB /
 * thinkKB, and db.ts registers no `idb` gauge.
 */
import * as fs from 'fs';
import * as path from 'path';
import { chatGaugeValues, stringChars } from '../chatFlightGauge';
import { liveTurnValues, trackLiveTurn } from '../turnFlightGauge';
import { readFlightGauges } from '../flightRecorder';

const SRC = path.resolve(__dirname, '..', '..');
const read = (rel: string) => fs.readFileSync(path.join(SRC, rel), 'utf8');
const KB = 1024;
const NONE = new Map<string, string>();

describe('stringChars', () => {
    it('sums string lengths through arrays and objects, and stops at the depth', () => {
        expect(stringChars({ a: 'xx', b: [{ c: 'yyy' }, 4, null], d: true })).toBe(5);
        expect(stringChars({ a: { b: { c: 'deep' } } }, 2)).toBe(0);
        expect(stringChars({ a: { b: { c: 'deep' } } }, 3)).toBe(4);
        expect(stringChars(undefined)).toBe(0);
    });

    it('terminates on a cycle', () => {
        const o: any = { s: 'ab' };
        o.self = o;
        expect(stringChars(o)).toBeGreaterThanOrEqual(2);
    });
});

describe('chatGaugeValues: what the text figures do not read', () => {
    it('counts metadata of every conversation, shells and empty ones included', () => {
        const g = chatGaugeValues([
            { id: 'a', title: 't', _isShell: true, messages: [{ content: '' }, { content: '' }],
              handoff: { document: 'h'.repeat(40 * KB) } },
            { id: 'b', title: 't', messages: [], handoffDraft: { document: 'd'.repeat(10 * KB) } },
        ], 0, NONE);
        expect(g.handoffKB).toBe(50);
        expect(g.metaKB).toBe(50);            // ids and titles round away
        expect(g.metaMaxKB).toBe(40);
        expect(g.textKB).toBe(0);              // control: the text figure is unchanged
    });

    it('counts what messages hold besides content', () => {
        const g = chatGaugeValues([{ id: 'c', messages: [
            { content: 'q'.repeat(2 * KB) },
            { content: 'a'.repeat(1 * KB), parts: [{ type: 'tool', result: 'r'.repeat(30 * KB) }],
              images: [{ data: 'i'.repeat(20 * KB) }] },
        ] }], 0, NONE);
        expect(g.textKB).toBe(3);
        expect(g.partsKB).toBe(30);
        expect(g.attachKB).toBe(20);
        expect(g.msgExtraKB).toBe(50);
    });

    it('counts thinking blocks when given, and reads zero when not', () => {
        const thinking = new Map([['t1', [{ content: 'x'.repeat(8 * KB), complete: true }]], ['t2', []]]);
        expect(chatGaugeValues([], 0, NONE, thinking)).toMatchObject({ thinkTurns: 2, thinkKB: 8 });
        expect(chatGaugeValues([], 0, NONE)).toMatchObject({ thinkTurns: 0, thinkKB: 0 });
    });
});

describe('turns gauge', () => {
    it('reports a call while tracked and forgets it after', () => {
        let content = 'x'.repeat(5 * KB);
        const inputs = new Map<string, unknown>([['t1', { cmd: 'y'.repeat(2 * KB) }]]);
        const messages = [{ content: 'm'.repeat(3 * KB) }, { content: 'n' }];
        const stop = trackLiveTurn(messages, true, { contentChars: () => content.length, toolInputs: () => inputs },
            1_000_000);
        try {
            expect(liveTurnValues(1_000_000 + 10 * 60000)).toMatchObject({
                live: 1, attached: 1, liveKB: 5, liveMaxKB: 5, sentMsgs: 2, sentKB: 3,
                toolInputs: 1, toolInputKB: 2, oldestMin: 10,
            });
            content += 'x'.repeat(5 * KB);       // read when sampled, not when tracked
            expect(liveTurnValues().liveKB).toBe(10);
            // It is what the recorder samples.
            expect(readFlightGauges().turns).toMatchObject({ live: 1 });
        } finally {
            stop();
        }
        expect(liveTurnValues()).toMatchObject({ live: 0, liveKB: 0, oldestMin: 0 });
    });

    it('a probe that throws does not stop the gauge', () => {
        const stop = trackLiveTurn([], false, {
            contentChars: () => { throw new Error('gone'); },
            toolInputs: () => { throw new Error('gone'); },
        });
        try {
            expect(liveTurnValues()).toMatchObject({ live: 1, attached: 0, liveKB: 0, toolInputs: 0 });
        } finally {
            stop();
        }
    });
});

describe('wiring', () => {
    it('sendPayload is tracked before its main try and untracked first in its finally', () => {
        const api = read('apis/chatApi.ts');
        const body = api.slice(api.indexOf('export const sendPayload'));
        const track = body.indexOf('const untrackLiveTurn = trackLiveTurn(messages, reattach');
        const tryAt = body.indexOf('\n    try {\n        // Filter out empty messages');
        expect(track).toBeGreaterThan(-1);
        expect(tryAt).toBeGreaterThan(track);
        const fin = body.indexOf('\n    } finally {', tryAt);
        expect(fin).toBeGreaterThan(-1);
        expect(body.slice(fin, fin + 60)).toContain('untrackLiveTurn();');
        expect(body.slice(track, track + 250)).toContain('currentContent.length');
        expect(body.slice(track, track + 250)).toContain('toolInputsMap');
    });

    it('ChatContext gives the chat gauge the thinking blocks', () => {
        const src = read('context/ChatContext.tsx');
        const at = src.indexOf("registerFlightGauge('chat'");
        expect(src.slice(at, at + 400)).toContain('reasoningContentMapRef.current');
        expect(src).toMatch(/reasoningContentMapRef\.current = reasoningContentMap;/);
    });

    it('db.ts registers the idb gauge from the shell cache', () => {
        const src = read('utils/db.ts');
        expect(src).toContain("registerFlightGauge('idb', () => db.shellCacheStats())");
    });
});
