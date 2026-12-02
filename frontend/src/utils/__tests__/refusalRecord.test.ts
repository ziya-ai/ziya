/**
 * utils/refusalRecord.ts: the client half of refusal diagnostics
 * (design/refusal-diagnostics.md).
 *
 * The records are ones the server builds: refusalRecordFixture.json is
 * pinned to app/utils/refusal_details.refusal_record by
 * tests/test_refusal_record.py, so a change on either side fails a suite.
 *
 * Reported 2026-12-01: a refusal showed "(Partial response preserved - 24
 * characters)"; the 24 characters were one thinking marker.
 */
import fixture from './refusalRecordFixture.json';
import {
    RefusalRecord, durText, hasRefusal, isRefusalRecord, newInRequestText,
    refusalMessageContent, refusalPartial, reportText, sentText, stashRefusal, stripNodes,
    takeRefusal, turnIndices, visibleText,
} from '../refusalRecord';
import { thinkingMarker } from '../thinkingBlocks';

const rec = (name: keyof typeof fixture): RefusalRecord => JSON.parse(JSON.stringify(fixture[name]));
const MARKER = `\n\n${thinkingMarker('4wt3c94', 0)}\n\n`;
const kinds = (r: RefusalRecord) => stripNodes(r).map(node => node.kind);

describe('the record on its way to the transcript', () => {
    it('accepts what the server builds and nothing else', () => {
        (Object.keys(fixture) as (keyof typeof fixture)[]).forEach(k => expect(isRefusalRecord(fixture[k])).toBe(true));
        expect(isRefusalRecord({ summary: 'x' })).toBe(false);
        expect(isRefusalRecord(null)).toBe(false);
    });

    it('is taken once, by the conversation it was stashed for, with the reasoning it streamed', () => {
        stashRefusal('c1', rec('reasoning'), { turnId: '4wt3c94', blocks: 1 });
        expect(hasRefusal('c1')).toBe(true);
        expect(takeRefusal('c2')).toBeNull();
        const got = takeRefusal('c1');
        expect(got?.category).toBe('cyber');
        expect(got?.reasoning).toEqual({ turnId: '4wt3c94', blocks: 1 });
        expect(takeRefusal('c1')).toBeNull();
        // No reasoning streamed: nothing to point at.
        stashRefusal('c1', rec('afterTools'), { turnId: 'x', blocks: 0 });
        expect(takeRefusal('c1')?.reasoning).toBeUndefined();
        stashRefusal('c1', rec('reasoning'));
        stashRefusal('c1', { not: 'a record' });
        expect(hasRefusal('c1')).toBe(false);
    });

    it('the message text is the plain summary', () => {
        const r = rec('reasoning');
        expect(refusalMessageContent(r)).toBe(r.summary);
        expect(r.summary).toContain('category: cyber');
        expect(r.summary).not.toMatch(/<(div|details|button)/);
    });
});

describe('what streamed before the stop', () => {
    it('a thinking marker alone is not a response', () => {
        expect(MARKER).toHaveLength(24);            // the reported "24 characters"
        expect(visibleText(MARKER)).toBe('');
        expect(visibleText(`${MARKER}Here is how`)).toBe('Here is how');
        expect(visibleText(undefined)).toBe('');
    });

    it('nothing is kept for markers alone, or without a record', () => {
        expect(refusalPartial('none', 'some text')).toBeNull();
        stashRefusal('c1', rec('reasoning'));
        expect(refusalPartial('c1', MARKER)).toBeNull();
        expect(takeRefusal('c1')?.partial).toBeUndefined();
    });

    it("the refused response's own partial answer is kept muted, and the card is told", () => {
        stashRefusal('c1', rec('midAnswer'));
        const partial = refusalPartial('c1', `${MARKER}Here is how you\n\n`);
        expect(partial?.muted).toBe(true);
        expect(partial?.turnStatus).toBe('error');
        expect(partial?.content.startsWith(`${MARKER}Here is how you\n\n[Incomplete:`)).toBe(true);
        expect(partial?.content).toContain('not sent with later turns');
        expect(takeRefusal('c1')?.partial).toEqual({ muted: true });
    });

    it('work from earlier tool rounds stays unmuted', () => {
        stashRefusal('c1', rec('afterTools'));
        const partial = refusalPartial('c1', 'Read three files.\n');
        expect(partial?.muted).toBeUndefined();
        expect(partial?.content).toBe("Read three files.\n\n[The provider's safety classifier stopped this turn here.]");
        expect(takeRefusal('c1')?.partial).toEqual({ muted: false });
    });
});

describe('what the card derives', () => {
    it('the path to the stop follows the phase', () => {
        const reasoning = stripNodes(rec('reasoning'));
        expect(reasoning.map(x => x.kind)).toEqual(['sent', 'reasoning', 'stopped']);
        expect(reasoning[0].detail).toBe('585,298 input tokens');
        expect(reasoning[1].detail).toBe('10 s');
        expect(reasoning[2]).toMatchObject({ title: 'Stopped', detail: 'cyber', stopped: true });

        const after = stripNodes(rec('afterTools'));
        expect(after.map(x => x.kind)).toEqual(['sent', 'stopped']);
        expect(after[0].title).toBe('Sent after 3 tool rounds');
        expect(after[1].title).toBe('Declined');

        expect(kinds(rec('midAnswer'))).toEqual(['sent', 'reasoning', 'answer', 'stopped']);
        expect(stripNodes(rec('midAnswer'))[2].detail).toBe('1,234 characters');

        const ladder = stripNodes(rec('ladder'));
        expect(ladder.map(x => x.kind)).toEqual(['retried', 'sent', 'stopped']);
        expect(ladder[0].detail).toBe('2× with less context');
        expect(ladder[2].detail).toBe('no category given');
    });

    it('says what was sent and what was new in it', () => {
        expect(sentText(rec('reasoning'))).toBe(
            'System prompt 1,063 characters (1,013 of it file context), conversation 20 characters '
            + 'in 1 message, 143 tool definitions.');
        expect(newInRequestText(rec('reasoning'))).toMatch(/first request of the conversation/);
        expect(newInRequestText(rec('afterTools'))).toBe(
            'The request before this one, in the same turn, was accepted. Added since: the results of '
            + 'mcp_fetch (5,000 characters), file_read (40 characters).');
        const r = rec('afterTools');
        r.newInRequest = { basis: 'previous_response', count: 1, items: [{ kind: 'user_message' }] };
        expect(newInRequestText(r)).toMatch(/your message/);
    });

    it('the report names the request, and leaves out what is unknown', () => {
        const text = reportText(rec('reasoning'));
        ['Category: cyber', 'Request ID: req-123', 'Model: us.anthropic.claude-fable-5-2 (bedrock)',
            'cache write 583,193', 'Time since the request was sent: 2 min 21 s'].forEach(s => expect(text).toContain(s));
        expect(reportText(rec('ladder'))).not.toContain('Request ID');
        expect(reportText(rec('ladder'))).toContain('Category: not given');
    });

    it('durations', () => {
        expect([durText(0.4), durText(10.2), durText(141.2), durText(null)]).toEqual(
            ['under 1 s', '10 s', '2 min 21 s', '']);
    });

    it("a card's turn runs from its question to the card, without local notices", () => {
        const m = (role: string, muted = false) => ({ role, content: 'x', muted } as any);
        const messages = [m('human'), m('assistant'), m('human'), m('system', true), m('assistant', true), m('assistant')];
        expect(turnIndices(messages, 5)).toEqual([2, 4, 5]);
        expect(turnIndices(messages, 1)).toEqual([0, 1]);
        expect(turnIndices([m('assistant')], 0)).toEqual([0]);
    });
});
