/**
 * @jest-environment jsdom
 *
 * The running-turn watcher keeps polling when one poll is never answered.
 *
 * ChatTurnReattachWatcher polls GET /api/chat/turns/active every 4 s, one
 * request at a time.  With one request left unanswered the watcher sent
 * nothing more (measured on the 2026-12-04 stall hunt), so the tab stopped
 * attaching to turns the server started: spawned children and posts from
 * other conversations showed no live text and no spinner.
 *
 * The real component and the real fetchActiveChatTurns; only the network
 * and the contexts are replaced.
 */
import React from 'react';
import { render, act } from '@testing-library/react';

const mockActiveChat = {
    streamingConversations: new Set<string>(),
    currentConversationId: 'viewed',
    currentMessages: [{ role: 'human', content: 'q' }] as any[],
    addStreamingConversation: jest.fn(),
    removeStreamingConversation: jest.fn(),
};
const mockConvList = { conversations: [] as any[], hasLoadedConversations: true };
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
import { ACTIVE_CHAT_TURNS_EVENT, SERVER_TURN_POLL_MS } from '../../utils/chatTurnReattach';

describe('the running-turn poll', () => {
    let polls: number;
    let answerFrom: number;
    beforeEach(() => {
        jest.useFakeTimers();
        polls = 0; answerFrom = Infinity;
        mockSend.mockReset().mockResolvedValue('ok');
        (reattach.fetchChatTurnStatus as jest.Mock).mockReset().mockResolvedValue(null);
        (reattach.fetchChatTurnStatuses as jest.Mock).mockReset().mockResolvedValue([]);
        (global as any).fetch = jest.fn((url: string, init?: RequestInit) => {
            if (!String(url).includes('/api/chat/turns/active')) {
                return Promise.resolve({ ok: true, status: 200, json: async () => ({}) });
            }
            polls += 1;
            if (polls >= answerFrom) {
                return Promise.resolve({ ok: true, status: 200, json: async () => ({ turns: [] }) });
            }
            return new Promise((_resolve, reject) => {
                init?.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
            });
        });
    });
    afterEach(() => { jest.clearAllTimers(); jest.useRealTimers(); });

    it('continues after a poll the server never answers', async () => {
        const seen = jest.fn();
        window.addEventListener(ACTIVE_CHAT_TURNS_EVENT, seen);
        let view: ReturnType<typeof render>;
        await act(async () => { view = render(<ChatTurnReattachWatcher />); });
        await act(async () => { await Promise.resolve(); });
        expect(polls).toBe(1);                                   // the poll started
        for (let i = 0; i < 5; i++) {
            await act(async () => { jest.advanceTimersByTime(SERVER_TURN_POLL_MS); });
        }
        expect(polls).toBeGreaterThanOrEqual(2);                 // 20 s later it has asked again
        answerFrom = polls + 1;
        for (let i = 0; i < 4; i++) {
            await act(async () => { jest.advanceTimersByTime(SERVER_TURN_POLL_MS); });
        }
        // An answered poll reaches the rest of the app again.
        expect(seen.mock.calls.some(c => Array.isArray((c[0] as CustomEvent).detail?.statuses))).toBe(true);
        window.removeEventListener(ACTIVE_CHAT_TURNS_EVENT, seen);
        view!.unmount();
    });
});
