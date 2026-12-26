/**
 * Message list keys must be unique among siblings.
 *
 * Reported 2026-12-24: after "New chat" the pane showed three messages of an
 * earlier conversation above "No messages in this conversation yet".  The
 * three nodes carried one React key (msg-frag-4e8fa406…) and still had live
 * fibers: the in-memory list had held that id twice, and each progressive
 * window step (which prepends, so React reconciles by key map) stranded one
 * node that nothing ever removed.
 */
import * as fs from 'fs';
import * as path from 'path';
import { messageRenderKeys, duplicateMessageIds } from '../messageKeys';

describe('messageRenderKeys', () => {
    it('gives the bare id to a list without duplicates', () => {
        expect(messageRenderKeys([{ id: 'a' }, { id: 'b' }])).toEqual(['a', 'b']);
    });

    it('never returns the same key twice when an id repeats', () => {
        const keys = messageRenderKeys([{ id: 'a' }, { id: 'x' }, { id: 'x' }, { id: 'x' }]);
        expect(new Set(keys).size).toBe(keys.length);
        // Positive: the first occurrence keeps its key, so a message is not
        // remounted when a duplicate appears after it.
        expect(keys[1]).toBe('x');
        expect(keys.slice(2)).toEqual(['x#1', 'x#2']);
    });

    it('keys an id-less message by its index, distinct from its neighbours', () => {
        const keys = messageRenderKeys([{ id: 'a' }, {}, {}]);
        expect(keys).toEqual(['a', '1', '2']);
    });

    it('is stable for existing messages when older ones are not in view', () => {
        // Keys are by absolute index over the whole list, so a window that
        // shows only the tail reads the same key for the same message.
        const all = [{ id: 'a' }, { id: 'b' }, { id: 'b' }];
        const keys = messageRenderKeys(all);
        expect(keys[2]).toBe('b#1');
        expect(messageRenderKeys(all)[2]).toBe(keys[2]);
    });
});

describe('duplicateMessageIds', () => {
    it('lists each repeated id once and ignores id-less messages', () => {
        expect(duplicateMessageIds([{ id: 'a' }, {}, {}, { id: 'x' }, { id: 'x' }, { id: 'x' }]))
            .toEqual(['x']);
        expect(duplicateMessageIds([{ id: 'a' }, { id: 'b' }])).toEqual([]);
    });
});

describe('Conversation.tsx uses the unique keys', () => {
    const SRC = fs.readFileSync(
        path.resolve(__dirname, '..', '..', 'components', 'Conversation.tsx'), 'utf8');

    it('keys the message fragment from messageRenderKeys, by absolute index', () => {
        expect(SRC).toMatch(/import \{ messageRenderKeys, duplicateMessageIds \} from '\.\.\/utils\/messageKeys';/);
        expect(SRC).toMatch(/const messageKeys = useMemo\(\(\) => messageRenderKeys\(currentMessages\), \[currentMessages\]\);/);
        expect(SRC).toMatch(/key=\{`msg-frag-\$\{messageKeys\[actualIndex\]/);
        // The id-only key is what allowed two siblings to collide.
        expect(SRC).not.toMatch(/key=\{`msg-frag-\$\{msg\.id \|\| actualIndex\}`\}/);
    });

    it('reports a duplicated id so its writer can be found', () => {
        expect(SRC).toMatch(/DUPLICATE_MESSAGE_ID/);
    });
});
