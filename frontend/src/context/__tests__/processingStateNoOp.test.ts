/**
 * updateProcessingState must not replace processingStates when the state is
 * unchanged.
 *
 * chatApi calls setProcessingState('idle') on EVERY content chunk
 * (apis/chatApi.ts, "Reset processing state when actual text content
 * arrives").  A fresh Map per call gave getProcessingState a new identity,
 * which changed the ActiveChatContext and ChatContext values, which
 * re-rendered every consumer per chunk: FolderTree and through it the
 * sidebar rows, ProjectSwitcher/ProjectManagerModal, MUIFileExplorer and
 * ModelConfigButton/ModelConfigModal.  Measured after the streamed-content
 * context split: ~10 GB sampled allocations over a 3-minute stream with no
 * history mounted, dominated by those components.
 *
 * Source-anchored because the updater is inline in ChatProvider, and booting
 * the real provider drags in IndexedDB and the server-sync loop.  The
 * behavioural half replays the updater body against real Maps.
 */
import * as fs from 'fs';
import * as path from 'path';

const SRC = fs.readFileSync(path.join(__dirname, '..', 'ChatContext.tsx'), 'utf8');
const CHAT_API = fs.readFileSync(path.join(__dirname, '..', '..', 'apis', 'chatApi.ts'), 'utf8');

function body(start: string, end: string): string {
    const s = SRC.indexOf(start);
    expect(s).toBeGreaterThan(-1);
    const e = SRC.indexOf(end, s);
    expect(e).toBeGreaterThan(s);
    return SRC.slice(s, e);
}

describe('updateProcessingState', () => {
    const update = body('const updateProcessingState = useCallback', '}, []);');

    it('returns the previous Map when the state is unchanged and recently stamped', () => {
        // lastUpdated feeds the sidebar's "time since last activity", so an
        // unchanged state is still re-stamped once it is 30 s old
        // (2026-11-02, ziya://chat/a697c9f8-868b-4da5-8706-3c77db3203d3/3).
        expect(update).toMatch(
            /cur\?\.state === state && Date\.now\(\) - cur\.lastUpdated < 30_000\)\s*return prev/);
    });

    it('still writes a new Map on a real transition', () => {
        expect(update).toMatch(/const next = new Map\(prev\)/);
        expect(update).toMatch(/next\.set\(conversationId/);
    });

    it('behaves as a no-op for a repeated state (replayed updater)', () => {
        // Rebuild the updater from its source so this exercises the real
        // logic, not a hand-copy.  Pulls the arrow passed to setProcessingStates.
        const m = update.match(/setProcessingStates\((prev => \{[\s\S]*?\n\s{8}\})\);/);
        expect(m).not.toBeNull();
        // eslint-disable-next-line no-new-func
        const make = new Function('conversationId', 'state',
            `return (${m![1].replace(/: [A-Za-z<>, ]+(?=[,)=])/g, '')});`);
        const first = make('c1', 'idle')(new Map());
        expect(first.get('c1').state).toBe('idle');
        // Same state: identical reference, so no context value changes.
        expect(make('c1', 'idle')(first)).toBe(first);
        // Transition: a new Map with the new state.
        const moved = make('c1', 'processing_tools')(first);
        expect(moved).not.toBe(first);
        expect(moved.get('c1').state).toBe('processing_tools');

        // Same state again, but the stamp is 30 s old: one refresh, so a long
        // text stream re-renders once per half minute, not once per chunk.
        const stamped = first.get('c1').lastUpdated;
        const now = jest.spyOn(Date, 'now');
        try {
            now.mockReturnValue(stamped + 29_999);
            expect(make('c1', 'idle')(first)).toBe(first);
            now.mockReturnValue(stamped + 30_000);
            const refreshed = make('c1', 'idle')(first);
            expect(refreshed).not.toBe(first);
            expect(refreshed.get('c1')).toEqual({ state: 'idle', lastUpdated: stamped + 30_000 });
        } finally {
            now.mockRestore();
        }
    });
});

describe('removeStreamingConversation processing-state delete', () => {
    it('bails when the conversation has no processing state', () => {
        const remove = body('const removeStreamingConversation = useCallback', 'const addRunningTaskConversation');
        // Anchored on setProcessingStates: the setStreamedContentMap call in
        // the same function already has this shape and would match alone.
        expect(remove).toMatch(/setProcessingStates\(prev => \{\s*if \(!prev\.has\(id\)\) return prev;\s*const next = new Map\(prev\);\s*next\.delete\(id\)/);
    });
});

describe('the per-chunk caller this guards against', () => {
    it('chatApi still resets to idle on content (the reason the bail-out matters)', () => {
        // If this ever stops being per-chunk the guard is merely defensive;
        // if it stays, the guard above is load-bearing.
        expect(CHAT_API).toMatch(/currentContent \+= contentToAdd;[\s\S]{0,600}setProcessingState\('idle'\)/);
    });
});
