/**
 * @jest-environment jsdom
 *
 * The running-turn poll attaches to the server-started turn on screen and
 * only watches the others (death report of 2026-12-26: 135 attaches, 93
 * turns followed, 3.6 GB of heap).
 *
 * The real component, fetchActiveChatTurns and postTurnWatch; only the
 * network and the contexts are replaced.
 */
import React from 'react';
import { render, act } from '@testing-library/react';

const mockActiveChat = {
    streamingConversations: new Set<string>(),
    currentConversationId: 'viewed',
    currentMessages: [{ role: 'human', content: 'q' }] as any[],
    addStreamingConversation: jest.fn(),
    removeStreamingConversation: jest.fn(),
    addMessageToConversation: jest.fn(),
};
const mockConvList = {
    conversations: [] as any[], hasLoadedConversations: true, setConversations: jest.fn(),
};
const mockSend = jest.fn();

jest.mock('../../context/ActiveChatContext', () => ({ useActiveChat: () => mockActiveChat }));
jest.mock('../../context/ConversationListContext', () => ({ useConversationList: () => mockConvList }));
jest.mock('../../hooks/useSendPayload', () => ({ useSendPayload: () => ({ send: mockSend }) }));
jest.mock('../../utils/projectSync', () => ({ projectSync: { post: jest.fn() } }));
jest.mock('../../utils/chatTurnReattach', () => {
    const actual = jest.requireActual('../../utils/chatTurnReattach');
    return {
        ...actual,
        fetchChatTurnStatus: jest.fn(),
        fetchChatTurnStatuses: jest.fn(),
        probeOtherTabs: jest.fn(() => Promise.resolve()),
    };
});

import { ChatTurnReattachWatcher } from '../ChatTurnReattachWatcher';
import * as reattach from '../../utils/chatTurnReattach';
import { CHAT_TURN_ORPHANED_EVENT } from '../../utils/chatTurnReattach';

const turn = (id: string, over: Record<string, unknown> = {}) => ({
    conversation_id: id, turn_id: `turn-${id}`, active: true, server_authored: true, held: false,
    cancelled: false, error: null, started_at: Date.now() / 1000, finished_at: null,
    subscribers: 0, buffered_frames: 3, dropped_frames: 0, ...over,
});
const human = { role: 'human', content: 'q', _timestamp: Date.now() };
const wait = (ms: number) => act(async () => { await new Promise(resolve => setTimeout(resolve, ms)); });

let active: any[];
let watchBodies: string[][];

beforeEach(() => {
    jest.clearAllMocks();
    active = [];
    watchBodies = [];
    mockActiveChat.streamingConversations = new Set();
    mockActiveChat.currentConversationId = 'viewed';
    mockConvList.conversations = ['viewed', 'bg1', 'bg2'].map(id => ({ id, messages: [human] }));
    mockSend.mockReset().mockResolvedValue('ok');
    (reattach.fetchChatTurnStatus as jest.Mock).mockReset().mockResolvedValue(null);
    (reattach.fetchChatTurnStatuses as jest.Mock).mockReset().mockResolvedValue([]);
    (global as any).fetch = jest.fn((url: string, init?: RequestInit) => {
        if (String(url).includes('/api/chat/turns/active')) {
            return Promise.resolve({ ok: true, status: 200, json: async () => ({ turns: active }) });
        }
        if (String(url).includes('/api/chat/turns/watch')) {
            watchBodies.push(JSON.parse(String(init?.body)).conversation_ids);
        }
        return Promise.resolve({ ok: true, status: 200, json: async () => ({}) });
    });
    jest.spyOn(Math, 'random').mockReturnValue(0);
});
afterEach(() => { (Math.random as jest.Mock).mockRestore?.(); });

describe('the running-turn poll', () => {
    it('attaches to the turn on screen and watches the rest', async () => {
        active = [turn('viewed'), turn('bg1'), turn('bg2'), turn('unknown')];
        const view = render(<ChatTurnReattachWatcher />);
        await wait(400);
        expect(mockSend.mock.calls.map(c => c[0].conversationId)).toEqual(['viewed']);
        expect(mockSend.mock.calls[0][0]).toMatchObject({ reattach: true });
        expect(mockActiveChat.addStreamingConversation.mock.calls.map(c => c[0])).toEqual(['viewed']);
        expect(watchBodies[0]).toEqual(['bg1', 'bg2']);
        view.unmount();
    });

    it('attaches to nothing when only off-screen turns run', async () => {
        active = [turn('bg1')];
        const view = render(<ChatTurnReattachWatcher />);
        await wait(400);
        expect(mockSend).not.toHaveBeenCalled();
        expect(mockActiveChat.addStreamingConversation).not.toHaveBeenCalled();
        expect(watchBodies).toEqual([['bg1']]);
        view.unmount();
    });

    it('does not watch a turn already streaming in this tab', async () => {
        active = [turn('bg1'), turn('bg2')];
        mockActiveChat.streamingConversations = new Set(['bg1']);
        const view = render(<ChatTurnReattachWatcher />);
        await wait(400);
        expect(watchBodies).toEqual([['bg2']]);
        view.unmount();
    });
});

describe('the reload sweep', () => {
    it('does not attach to a running server turn off screen; a browser-started one still is', async () => {
        (reattach.fetchChatTurnStatuses as jest.Mock).mockResolvedValue(
            [turn('bg1'), turn('bg2', { server_authored: false })]);
        const view = render(<ChatTurnReattachWatcher />);
        await wait(400);
        expect(mockSend.mock.calls.map(c => c[0].conversationId)).toEqual(['bg2']);
        view.unmount();
    });
});

describe('an orphaned server turn off screen', () => {
    it('is watched, not taken over', async () => {
        const view = render(<ChatTurnReattachWatcher />);
        await wait(50);
        (reattach.fetchChatTurnStatus as jest.Mock).mockResolvedValue(turn('bg1'));
        window.dispatchEvent(new CustomEvent(CHAT_TURN_ORPHANED_EVENT, { detail: { conversationId: 'bg1' } }));
        await wait(500);
        expect(mockSend).not.toHaveBeenCalled();
        expect(watchBodies).toEqual([['bg1']]);
        view.unmount();
    });

    it('control: a browser-started one is still taken over', async () => {
        const view = render(<ChatTurnReattachWatcher />);
        await wait(50);
        (reattach.fetchChatTurnStatus as jest.Mock).mockResolvedValue(turn('bg1', { server_authored: false }));
        window.dispatchEvent(new CustomEvent(CHAT_TURN_ORPHANED_EVENT, { detail: { conversationId: 'bg1' } }));
        await wait(500);
        expect(mockSend.mock.calls.map(c => c[0].conversationId)).toEqual(['bg1']);
        view.unmount();
    });
});
