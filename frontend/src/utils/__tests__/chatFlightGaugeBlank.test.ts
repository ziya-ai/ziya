/**
 * `blankFull`: conversations that count as fully loaded but hold only one
 * or two messages with no text.  That is a shell that lost its marker; in
 * the reports of 2026-12-19 and 2026-12-20 `full` jumped by over a thousand
 * in a minute while the stored text did not grow, and the gauge could only
 * imply what they were.
 */
import { chatGaugeValues } from '../chatFlightGauge';

const NONE = new Map<string, string>();

describe('chatGaugeValues.blankFull', () => {
    it('counts marker-less blank records, and nothing else', () => {
        const g = chatGaugeValues([
            { id: 'shell', _isShell: true, messages: [{ content: '' }, { content: '' }] },
            { id: 'lost-marker', messages: [{ content: '' }, { content: '' }] },
            { id: 'lost-marker-1', messages: [{ content: '' }] },
            { id: 'new', messages: [{ content: 'hello' }] },
            { id: 'short', messages: [{ content: 'q' }, { content: '' }] },
            { id: 'long-blank', messages: [{ content: '' }, { content: '' }, { content: '' }] },
            { id: 'real', messages: [{ content: 'q' }, { content: 'a' }, { content: 'q2' }] },
        ], 0, NONE);
        expect(g.blankFull).toBe(2);
        expect(g.full).toBe(6);          // unchanged meaning: everything that is not a shell
        expect(g.loaded).toBe(7);
    });

    it('is zero for a healthy list', () => {
        const g = chatGaugeValues([
            { id: 'shell', _isShell: true, messages: [{ content: '' }, { content: '' }] },
            { id: 'real', messages: [{ content: 'q' }, { content: 'a' }] },
        ], 0, NONE);
        expect(g.blankFull).toBe(0);
    });
});
