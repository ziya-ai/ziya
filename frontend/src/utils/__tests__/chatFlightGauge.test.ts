/**
 * @jest-environment jsdom
 *
 * The flight recorder's `chat` gauge must report the text of turns in
 * flight.  In the death reports of 2026-12-05 the heap went from 1 GB to
 * 3 GB with eight turns in flight while every figure the gauge reported
 * (stored messages, their text, stream starts and ends) stayed flat: the
 * in-flight text was not measured, so the report could not say what grew.
 *
 * DIRECTION: against the unpatched code utils/chatFlightGauge.ts does not
 * exist and the gauge in ChatContext.tsx never reads streamedContentMap.
 */
import * as fs from 'fs';
import * as path from 'path';
import { chatGaugeValues, IMAGE_SCAN_MIN_CHARS } from '../chatFlightGauge';
import {
    registerFlightGauge, readFlightGauges, classifyDeath, formatDeathReport,
    FlightRecord, SlowSample,
} from '../flightRecorder';
import { renderToolPart, ToolPart } from '../renderToolPart';

const SRC = path.resolve(__dirname, '..', '..');
const read = (rel: string) => fs.readFileSync(path.join(SRC, rel), 'utf8');
const KB = 1024;
const NONE = new Map<string, string>();

describe('chatGaugeValues', () => {
    it('counts stored messages, and tells shells from fully loaded conversations', () => {
        const g = chatGaugeValues([
            { id: 'shell', _isShell: true, messages: [{ content: '' }, { content: '' }] },
            { id: 'full', messages: [{ content: 'q'.repeat(2 * KB) }, { content: 'a'.repeat(6 * KB) }, null, { content: [1] }] },
            { id: 'empty', messages: [] },
            null,
        ], 3, NONE);
        expect(g).toMatchObject({
            convs: 4, loaded: 2, full: 1, msgs: 6, textKB: 8, maxMsgKB: 6, streaming: 3,
        });
    });

    it('counts the text of turns in flight apart from stored text', () => {
        const streamed = new Map([['a', 'x'.repeat(40 * KB)], ['b', 'y'.repeat(10 * KB)], ['c', '']]);
        const g = chatGaugeValues([{ id: 'full', messages: [{ content: 'a'.repeat(3 * KB) }] }], 2, streamed);
        expect(g).toMatchObject({ streamKB: 50, streamMaxKB: 40, streamEntries: 3, textKB: 3 });
        // Nothing in flight reads as zero, not as absent.
        expect(chatGaugeValues([], 0, NONE)).toMatchObject({ streamKB: 0, streamMaxKB: 0, streamEntries: 0 });
    });

    it('counts the inline images renderToolPart writes into the largest message', () => {
        const part: ToolPart = {
            type: 'tool', toolId: 't1', toolName: 'render_diagram', result: 'Rendered mermaid diagram',
            imageData: 'data:image/png;base64,' + 'A'.repeat(300 * KB),
        };
        const block = renderToolPart(part, '').display;
        expect(block).toContain('data:image/png;base64,');       // the producer still inlines it
        const turn = 'Two renders.\n' + block + block;
        const g = chatGaugeValues([{ id: 'c', messages: [{ content: 'short' }, { content: turn }] }], 0, NONE);
        expect(g.maxMsgImgs).toBe(2);
        // Two 300 KB images plus the tool blocks around them.
        expect(g.maxMsgKB).toBeGreaterThanOrEqual(600);
    });

    it('does not search a small message, and finds none in a large one without images', () => {
        const small = '<img src="data:image/png;base64,AAAA" />';
        expect(chatGaugeValues([{ id: 'c', messages: [{ content: small }] }], 0, NONE).maxMsgImgs).toBe(0);
        const large = 'plain text '.repeat(IMAGE_SCAN_MIN_CHARS / 10);
        const g = chatGaugeValues([{ id: 'c', messages: [{ content: large }] }], 0, NONE);
        expect(g.maxMsgKB).toBeGreaterThanOrEqual(IMAGE_SCAN_MIN_CHARS / KB);   // it was searched
        expect(g.maxMsgImgs).toBe(0);
    });
});

describe('through the flight recorder', () => {
    it('a report shows the in-flight text growing between two minute samples', () => {
        const streamed = new Map<string, string>();
        const unregister = registerFlightGauge('chat', () => chatGaugeValues([], streamed.size, streamed));
        try {
            const before = readFlightGauges();
            expect(before.chat.streamKB).toBe(0);
            streamed.set('conv-a', 'x'.repeat(4096 * KB));
            const after = readFlightGauges();
            expect(after.chat.streamKB).toBe(4096);

            const slow: SlowSample[] = [
                { t: 1_000_000, h: 1000, dom: 1881, g: before },
                { t: 1_060_000, h: 3000, dom: 1881, g: after },
            ];
            const rec: FlightRecord = {
                v: 1, tabId: 't1', started: 900_000, beat: 1_060_000, ended: false,
                path: '/', limit: 4192, fine: [{ t: 1_060_000, h: 3000, l: 0, n: 0, v: 1 }],
            };
            const text = formatDeathReport(classifyDeath(rec, slow, {
                sameTab: true, discarded: false, navType: 'reload', now: 1_100_000,
            }));
            expect(text).toContain('chat.streamKB: 0 -> 4096');
            expect(text).toContain('chat.streamEntries: 0 -> 1');
        } finally {
            unregister();
        }
        expect(readFlightGauges().chat).toBeUndefined();
    });
});

describe('wiring', () => {
    it('ChatContext feeds the gauge the live conversation list and the in-flight map', () => {
        const src = read('context/ChatContext.tsx');
        const at = src.indexOf("registerFlightGauge('chat'");
        expect(at).toBeGreaterThan(-1);
        const call = src.slice(at, at + 400);
        expect(call).toContain('chatGaugeValues(');
        expect(call).toContain('conversationsRef.current');
        expect(call).toContain('streamingConversationsRef.current');
        expect(call).toContain('streamedContentMapRef.current');
    });

    it('sends, attaches and mux open/close are counted where they happen', () => {
        const api = read('apis/chatApi.ts');
        const body = api.slice(api.indexOf('export const sendPayload'));
        expect(body.slice(0, 3000)).toContain("bumpFlightCounter(reattach ? 'turnAttach' : 'turnSend')");
        const mux = read('utils/chatTurnMux.ts');
        const kill = mux.slice(mux.indexOf('function killMux'), mux.indexOf('function idleCheck'));
        expect(kill).toContain("bumpFlightCounter('muxClosed')");
        const open = mux.slice(mux.indexOf('async function openMux'), mux.indexOf('async function getMux'));
        expect(open).toContain("bumpFlightCounter('muxOpen')");
    });
});
