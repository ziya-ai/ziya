/**
 * Switching to a conversation must not pass through an empty view.
 *
 * Reported: clicking a conversation showed an empty view with the composer,
 * as if a new conversation had been created, until the target conversation
 * replaced it; longer conversations made the gap longer.  Cause:
 * loadConversation set the current id first and read the shell's body from
 * IndexedDB afterwards, so the view rendered the shell (stripped first+last
 * messages, or none) for the length of the read.
 *
 * Fix: read locally first (bounded), commit body + switch together, and show
 * a loading placeholder for a record still awaiting its body.  The helpers are
 * tested directly; the wiring in ChatContext and Conversation (neither is
 * rendered in this repo's tests) is pinned by source anchors.
 */
import * as fs from 'fs';
import * as path from 'path';
import {
    SWITCH_HYDRATE_BUDGET_MS, BUDGET_EXPIRED, withinBudget, usableLocalBody, isAwaitingBody,
} from '../switchHydration';

const read = (rel: string) => fs.readFileSync(path.join(__dirname, '..', '..', rel), 'utf8');
const slice = (src: string, start: string, end: string) => {
    const s = src.indexOf(start);
    expect(s).toBeGreaterThan(-1);
    const e = src.indexOf(end, s + start.length);
    expect(e).toBeGreaterThan(s);
    return src.slice(s, e);
};

const msg = (id: string, content: string) => ({ id, role: 'human', content }) as any;

describe('withinBudget', () => {
    beforeEach(() => jest.useFakeTimers());
    afterEach(() => jest.useRealTimers());

    it('returns the value when the read settles in time', async () => {
        const p = withinBudget(Promise.resolve('body'), 100);
        await expect(p).resolves.toBe('body');
    });

    it('returns BUDGET_EXPIRED when the read is slower than the budget', async () => {
        const p = withinBudget(new Promise(() => { /* never settles */ }), 100);
        jest.advanceTimersByTime(100);
        await expect(p).resolves.toBe(BUDGET_EXPIRED);
    });

    it('a failed read does not throw out of the switch', async () => {
        await expect(withinBudget(Promise.reject(new Error('idb')), 100)).resolves.toBe(BUDGET_EXPIRED);
    });

    it('the budget is bounded, so a stalled IndexedDB cannot freeze the click', () => {
        expect(SWITCH_HYDRATE_BUDGET_MS).toBeGreaterThan(0);
        expect(SWITCH_HYDRATE_BUDGET_MS).toBeLessThanOrEqual(2000);
    });
});

describe('usableLocalBody', () => {
    const shell = { messages: [msg('a', ''), msg('z', '')] };

    it('takes a stored body that has the text the shell stripped', () => {
        const stored = { messages: [msg('a', 'question'), msg('z', 'answer')] } as any;
        expect(usableLocalBody(shell as any, stored)).toBe(stored.messages);
    });

    it('takes a stored body with more messages', () => {
        const stored = { messages: [msg('a', ''), msg('b', ''), msg('z', '')] } as any;
        expect(usableLocalBody(shell as any, stored)).toBe(stored.messages);
    });

    it('refuses a stored shell, an empty record, and nothing at all', () => {
        expect(usableLocalBody(shell as any, { ...shell, _isShell: true } as any)).toBeNull();
        expect(usableLocalBody(shell as any, { messages: [] } as any)).toBeNull();
        expect(usableLocalBody(shell as any, null)).toBeNull();
    });

    it('refuses a stored body thinner than what is in memory', () => {
        const full = { messages: [msg('a', 'long question'), msg('z', 'long answer')] };
        expect(usableLocalBody(full as any, { messages: [msg('a', 'q')] } as any)).toBeNull();
    });
});

describe('isAwaitingBody', () => {
    it('a shell with stripped messages is awaiting its body', () => {
        expect(isAwaitingBody({ messages: [msg('a', '')], _isShell: true } as any)).toBe(true);
    });

    it('a summary that knows of messages it does not hold is awaiting', () => {
        expect(isAwaitingBody({ messages: [], _isShell: true, _fullMessageCount: 12 } as any)).toBe(true);
    });

    it('a really empty conversation is not (it shows "No messages")', () => {
        expect(isAwaitingBody({ messages: [], _isShell: true, _fullMessageCount: 0 } as any)).toBe(false);
        expect(isAwaitingBody({ messages: [] } as any)).toBe(false);
    });

    it('a hydrated conversation is not', () => {
        expect(isAwaitingBody({ messages: [msg('a', 'hi')] } as any)).toBe(false);
        expect(isAwaitingBody(undefined)).toBe(false);
    });
});

describe('loadConversation hydrates before it switches', () => {
    const load = slice(read('context/ChatContext.tsx'),
        'const loadConversation = useCallback(', 'const loadConversationAndScrollToMessage');

    it('reads IndexedDB within the budget before setting the current id', () => {
        const readAt = load.indexOf('await withinBudget(localRead, SWITCH_HYDRATE_BUDGET_MS)');
        const switchAt = load.indexOf('setCurrentConversationId(conversationId)');
        expect(readAt).toBeGreaterThan(-1);
        expect(switchAt).toBeGreaterThan(readAt);
        // The body is installed between the read and the switch, so both
        // land in one commit.
        const between = load.slice(readAt, switchAt);
        expect(between).toContain('usableLocalBody(convEntry, early)');
        expect(between).toMatch(/setConversations\(prev => prev\.map/);
    });

    it('a newer click wins: a superseded call neither switches nor clears loading', () => {
        const readAt = load.indexOf('await withinBudget(localRead');
        const guard = load.indexOf('userSelectedConversationRef.current !== conversationId', readAt);
        expect(guard).toBeGreaterThan(readAt);
        expect(guard).toBeLessThan(load.indexOf('setCurrentConversationId(conversationId)'));
        expect(load).toMatch(/if \(!superseded\) \{\s*setIsLoadingConversation\(false\);/);
        expect(load).toContain('if (isActualSwitch && !superseded)');
    });

    it('the lazy-load reuses the early read instead of reading again', () => {
        expect(load).toContain('let loaded = preHydrated;');
        expect(load).toContain('localRead ? await localRead');
    });

    it('server fetches still come after the switch', () => {
        const switchAt = load.indexOf('setCurrentConversationId(conversationId)');
        const before = load.slice(0, switchAt);
        expect(before).not.toContain('syncApi.');
        expect(load.indexOf('syncApi.bulkGetChats(')).toBeGreaterThan(switchAt);
        expect(load.indexOf('syncApi.getChat(')).toBeGreaterThan(switchAt);
    });
});

describe('the sidebar highlight moves on the click, not on the switch', () => {
    const ctx = read('context/ChatContext.tsx');
    const load = slice(ctx, 'const loadConversation = useCallback(', 'const loadConversationAndScrollToMessage');
    const history = read('components/MUIChatHistory.tsx');

    it('loadConversation marks the target before it reads, and clears it when done', () => {
        const mark = load.indexOf('setSelectingConversationId(conversationId)');
        expect(mark).toBeGreaterThan(-1);
        expect(mark).toBeLessThan(load.indexOf('await withinBudget(localRead'));
        // Cleared only by the call that was not superseded, so a newer
        // click's highlight is not taken away by the older call ending.
        const fin = load.slice(load.lastIndexOf('} finally {'));
        expect(fin).toMatch(/if \(!superseded\) \{[\s\S]{0,120}setSelectingConversationId\(null\)/);
    });

    it('the provider the sidebar reads carries it', () => {
        const mount = slice(ctx, '<ActiveChatProvider', 'currentMessages={currentMessages}');
        expect(mount).toContain('selectingConversationId={selectingConversationId}');
        const active = read('context/ActiveChatContext.tsx');
        expect(active).toContain('selectingConversationId: value.selectingConversationId ?? null');
    });

    it('the row highlight, unread dot and click check use it', () => {
        expect(history).toContain(
            'const highlightedConversationId = selectingConversationId || currentConversationId;');
        expect(history).toMatch(/isCurrentItem = isFolder\s*\? false : [^;]*=== highlightedConversationId/);
        expect(history).toMatch(/hasUnreadResponse = [^;]*!== highlightedConversationId/);
        const click = slice(history, 'const handleConversationClick = useCallback(', '}, [highlightedConversationId, loadConversation]);');
        expect(click).toContain('conversationId !== highlightedConversationId');
    });
});

describe('Conversation shows a placeholder, not the shell', () => {
    const conv = read('components/Conversation.tsx');

    it('withholds the shell messages while the body is awaited', () => {
        expect(conv).toMatch(/const awaitingBody = isAwaitingBody\(/);
        expect(conv).toMatch(/const displayMessages = awaitingBody \? \[\]/);
        // A live turn is never hidden.
        expect(conv).toMatch(/awaitingBody = isAwaitingBody\([\s\S]{0,200}!streamingConversations\.has\(currentConversationId\)/);
    });

    it('the empty-state branch tells loading apart from a really empty conversation', () => {
        const fallback = slice(conv, 'Fallback for when no messages to display', 'Conversation.displayName');
        expect(fallback).toContain('awaitingBody ?');
        expect(fallback).toContain('Loading conversation…');
        expect(fallback).toContain('No messages in this conversation yet.');
    });
});
