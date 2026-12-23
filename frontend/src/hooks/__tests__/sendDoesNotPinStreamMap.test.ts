/**
 * A turn in flight must not keep the stream map it was sent with.
 *
 * streamedContentMap is replaced on every flush of every stream (a new Map,
 * holding a new flat copy of the text that changed).  sendPayload used to
 * take the map as a parameter, read it once, and then stay suspended for
 * the whole turn.  An async function keeps its parameters for as long as it
 * is suspended, so each turn in flight held the generation it was sent
 * with, and through it one superseded copy of the text of every other turn
 * streaming at that moment.
 *
 * Death report of 2026-12-05 (heap 3473 of 4192 MB): 56 turns in flight in
 * one tab, each attached by ChatTurnReattachWatcher, 46 MB of streamed
 * text, one turn at 25 MB.  A model of those figures holds 1.8 GB with the
 * map as a parameter and 0.09 GB without.
 *
 * The attach test runs the real send path (useSendPayload -> sendPayload)
 * up to a request that never answers, then checks that the map is
 * collectable.  It fails when sendPayload, or anything it leaves suspended,
 * holds the map.
 */
import { renderHook } from '@testing-library/react';
import * as fs from 'fs';
import * as path from 'path';
import * as v8 from 'v8';
import * as vm from 'vm';

const mockStreamedRef = {
    current: { streamedContentMap: new Map<string, string>(), reasoningContentMap: new Map() },
};
const mockActiveChat = {
    currentConversationId: 'viewed',
    currentMessages: [],
    setStreamedContentMap: jest.fn(),
    setIsStreaming: jest.fn(),
    removeStreamingConversation: jest.fn(),
    addMessageToConversation: jest.fn(),
    updateProcessingState: jest.fn(),
    setReasoningContentMap: jest.fn(),
};
jest.mock('../../context/ActiveChatContext', () => ({ useActiveChat: () => mockActiveChat }));
jest.mock('../../context/StreamedContentContext', () => ({ useStreamedContentRef: () => mockStreamedRef }));
jest.mock('../../context/ProjectContext', () => ({
    useProject: () => ({ currentProject: null, activeSkillPrompts: undefined }),
}));
jest.mock('../../context/FolderContext', () => ({ useFolderContext: () => ({ checkedKeys: [] }) }));
jest.mock('../useResolvedModelPin', () => ({ useResolvedModelPin: () => ({ resolveFor: () => null }) }));
jest.mock('../useResearchMode', () => ({
    useResearchMode: () => ({
        resolveFor: () => ({ rigor: 'standard', evidence: 'off', posture: 'act', output: 'conversational' }),
    }),
}));

// eslint-disable-next-line import/first
import { useSendPayload } from '../useSendPayload';

v8.setFlagsFromString('--expose-gc');
const gc: () => void = vm.runInNewContext('gc');
/** A WeakRef target stays alive until the current job ends, so yield first. */
const collect = async () => {
    for (let i = 0; i < 4; i++) {
        await new Promise(resolve => setTimeout(resolve, 0));
        gc();
    }
};

const TEXT = 'x'.repeat(4096);
// A suspended async function is reachable only through the promise it
// awaits, so these are held for the life of the file.  In the page the
// stream reader plays this part.
const never: Promise<never> = new Promise(() => undefined);
const suspended: Promise<unknown>[] = [];

describe('a turn in flight and the stream map', () => {
    const realFetch = (global as any).fetch;
    const realWebSocket = (globalThis as any).WebSocket;
    let fetchMock: jest.Mock;

    beforeEach(() => {
        // With a WebSocket the viewed turn rides the shared socket
        // (muxCarriesViewedTurn).  These cases are about the dedicated HTTP
        // stream, which is what a browser without the socket still uses.
        (globalThis as any).WebSocket = undefined;
        jest.spyOn(console, 'log').mockImplementation(() => undefined);
        jest.spyOn(console, 'warn').mockImplementation(() => undefined);
        fetchMock = jest.fn(() => never);   // the turn never answers
        (global as any).fetch = fetchMock;
    });
    afterEach(() => {
        (global as any).fetch = realFetch;
        (globalThis as any).WebSocket = realWebSocket;
        jest.restoreAllMocks();
    });

    it('the check itself sees a pin: a suspended async function keeps a parameter', async () => {
        const hold = async (map: Map<string, string>) => { await never; return map.size; };
        let pinned: Map<string, string> | null = new Map([['a', TEXT]]);
        let free: Map<string, string> | null = new Map([['a', TEXT]]);
        const pinnedRef = new WeakRef(pinned);
        const freeRef = new WeakRef(free);
        suspended.push(hold(pinned));
        pinned = null;
        free = null;
        await collect();
        expect(pinnedRef.deref() !== undefined).toBe(true);
        expect(freeRef.deref() === undefined).toBe(true);
    });

    it('an attached turn does not hold the map generation it was sent with', async () => {
        // Skip the feedback socket: sendPayload connects one unless this
        // conversation already has it.
        await import('../../apis/chatApi');
        (window as any).feedbackWebSocketReady = true;
        (window as any).feedbackWebSocket.conversationId = 'child-1';

        // Another turn is streaming when this one is attached.
        let generation: Map<string, string> | null = new Map([['other-turn', TEXT]]);
        const held = new WeakRef(generation);
        mockStreamedRef.current = { streamedContentMap: generation, reasoningContentMap: new Map() };

        const { result } = renderHook(() => useSendPayload());
        suspended.push(result.current.send({
            conversationId: 'child-1',
            question: '',
            messages: [],
            reattach: true,
            includeReasoning: true,
            isStreamingToCurrentConversation: true,
        }));
        await new Promise(resolve => setTimeout(resolve, 0));
        // The turn is in flight, suspended on its stream request.
        expect(fetchMock).toHaveBeenCalledWith(
            '/api/chat/turn/child-1/stream', expect.objectContaining({ method: 'GET' }));
        expect(mockActiveChat.setIsStreaming).toHaveBeenCalledWith(true);

        // The other turn flushes: the map is replaced, as chatApi's _doFlush does.
        mockStreamedRef.current = {
            streamedContentMap: new Map([['other-turn', TEXT + 'y']]), reasoningContentMap: new Map(),
        };
        generation = null;
        await collect();
        expect(held.deref() === undefined).toBe(true);
    });

    it('a fresh send still aborts a stream already active for the conversation', async () => {
        await import('../../apis/chatApi');
        (window as any).feedbackWebSocketReady = true;
        (window as any).feedbackWebSocket.conversationId = 'conv-2';
        const aborted: string[] = [];
        const onAbort = (e: Event) => aborted.push((e as CustomEvent).detail.conversationId);
        document.addEventListener('abortStream', onAbort);
        try {
            const { result } = renderHook(() => useSendPayload());
            // Marked streaming but no text yet (addStreamingConversation): not active.
            mockStreamedRef.current = { streamedContentMap: new Map([['conv-2', '']]), reasoningContentMap: new Map() };
            suspended.push(result.current.send({ conversationId: 'conv-2', question: 'q', messages: [] }));
            await new Promise(resolve => setTimeout(resolve, 0));
            expect(aborted).toEqual([]);
            // Text in the map: a stream is active, and the new send aborts it first.
            mockStreamedRef.current = { streamedContentMap: new Map([['conv-2', 'partial']]), reasoningContentMap: new Map() };
            suspended.push(result.current.send({ conversationId: 'conv-2', question: 'q', messages: [] }));
            await new Promise(resolve => setTimeout(resolve, 0));
            expect(aborted).toEqual(['conv-2']);
            // A reattach rejoins the running turn and never aborts it.
            suspended.push(result.current.send({ conversationId: 'conv-2', question: '', messages: [], reattach: true }));
            await new Promise(resolve => setTimeout(resolve, 0));
            expect(aborted).toEqual(['conv-2']);
        } finally {
            document.removeEventListener('abortStream', onAbort);
        }
    });
});

describe('the seam between useSendPayload and sendPayload', () => {
    const SRC = path.join(__dirname, '..', '..');
    const api = fs.readFileSync(path.join(SRC, 'apis', 'chatApi.ts'), 'utf8');
    const hook = fs.readFileSync(path.join(SRC, 'hooks', 'useSendPayload.ts'), 'utf8');

    it('sendPayload takes no stream map; the hook reads it and passes the answer', () => {
        const at = api.indexOf('export const sendPayload = async (');
        expect(at).toBeGreaterThan(-1);
        const signature = api.slice(at, api.indexOf('): Promise<string> => {', at));
        expect(signature).toContain('conversationId: string,');                       // control: the right slice
        expect(signature).not.toMatch(/:\s*(Readonly)?Map<string, string>\s*,/);
        expect(signature).toContain('streamAlreadyActive: boolean,');
        expect(hook).toContain('!!streamedRef.current.streamedContentMap.get(conversationId),');
        expect(hook).not.toMatch(/^\s*streamedRef\.current\.streamedContentMap,\s*$/m);
    });
});
