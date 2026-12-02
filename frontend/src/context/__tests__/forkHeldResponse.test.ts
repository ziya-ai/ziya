/**
 * A fork taken while the source's turn is held for its diffs to be applied
 * (design/await-diff-apply.md) includes the held response.
 *
 * The held response is finished but is not a stored message until the turn
 * ends; it lives in streamedContentMap.  forkConversation copied
 * source.messages only, so the fork ended on the user's question with no
 * answer and showed "This question got no response" with a Retry button.
 *
 * DIRECTION: against the unpatched code utils/heldResponse does not exist
 * and forkConversation never reads streamedContentMapRef.
 */
import * as fs from 'fs';
import * as path from 'path';

import { applyDiffWaitEvent, clearDiffWait } from '../../utils/diffWaitStore';
import { heldResponseMessage } from '../../utils/heldResponse';

const WAITING = { type: 'diff_wait', state: 'waiting', total: 1, remaining: 1, remaining_paths: ['a.py'] };

describe('heldResponseMessage', () => {
    afterEach(() => { clearDiffWait('c1'); clearDiffWait('c2'); });

    it('returns the streamed text as an assistant message while the turn is held', () => {
        applyDiffWaitEvent('c1', WAITING);
        const msg = heldResponseMessage('c1', new Map([['c1', 'the answer\n```diff\n+x\n```\n']]));
        expect(msg?.role).toBe('assistant');
        expect(msg?.content).toBe('the answer\n```diff\n+x\n```\n');
        expect(typeof msg?._timestamp).toBe('number');
    });

    it('returns nothing for a response still being written (streaming, not held)', () => {
        // Same streamed text as above; only the hold differs.
        expect(heldResponseMessage('c1', new Map([['c1', 'half an ans']]))).toBeNull();
    });

    it('returns nothing once the hold has ended', () => {
        applyDiffWaitEvent('c1', WAITING);
        const map = new Map([['c1', 'the answer']]);
        expect(heldResponseMessage('c1', map)).not.toBeNull();   // control
        applyDiffWaitEvent('c1', { type: 'diff_wait', state: 'done', outcome: 'complete' });
        expect(heldResponseMessage('c1', map)).toBeNull();
    });

    it('is per conversation, and ignores blank text', () => {
        applyDiffWaitEvent('c1', WAITING);
        expect(heldResponseMessage('c2', new Map([['c2', 'other']]))).toBeNull();
        expect(heldResponseMessage('c1', new Map([['c1', '  \n']]))).toBeNull();
        expect(heldResponseMessage('c1', new Map())).toBeNull();
    });
});

describe('seam: forkConversation copies the held response into the fork', () => {
    const src = fs.readFileSync(path.join(__dirname, '../ChatContext.tsx'), 'utf8');
    const start = src.indexOf('const forkConversation = useCallback(');
    const end = src.indexOf('const toggleConversationGlobal = useCallback(', start);
    const body = src.slice(start, end);

    it('the fork body was found', () => {
        expect(start).toBeGreaterThan(-1);
        expect(end).toBeGreaterThan(start);
        expect(body).toContain('...source,');
    });

    it('reads the held response from the live streamed map', () => {
        expect(src).toMatch(/import \{ heldResponseMessage \} from '\.\.\/utils\/heldResponse';/);
        expect(body).toMatch(/heldResponseMessage\(conversationId, streamedContentMapRef\.current\)/);
    });

    it('takes it before the first await, so a hold that ends meanwhile is still copied', () => {
        const held = body.indexOf('heldResponseMessage(');
        expect(held).toBeGreaterThan(-1);
        expect(held).toBeLessThan(body.indexOf('await '));
    });

    it('appends it to the messages the fork is built from, after hydration', () => {
        const hydrated = body.indexOf('messages: res.messages');
        const appended = body.indexOf('[...source.messages, { ...held, id: uuidv4() }]');
        // The fork record itself, not the hydration line's `{ ...source, messages }`.
        const copy = body.indexOf('const forked:');
        expect(hydrated).toBeGreaterThan(-1);
        expect(appended).toBeGreaterThan(hydrated);
        expect(copy).toBeGreaterThan(appended);
    });
});
