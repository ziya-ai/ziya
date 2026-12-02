/**
 * ChatTurnReattachWatcher's recovery after a broken stream
 * (utils/streamBreakRecovery.ts), for a conversation that is NOT on screen:
 * the case the old save-partial-and-retry path left with half an answer.
 *
 * Renders the real component through mocked context modules, as
 * chatTurnReattachWatcher.test.tsx does.  Only the server probe is mocked;
 * the decision is the real one.
 */
import React from 'react';
import { render, act } from '@testing-library/react';

const mockActiveChat = {
    streamingConversations: new Set<string>(),
    currentConversationId: 'viewed',
    currentMessages: [] as any[],
    addStreamingConversation: jest.fn(),
    removeStreamingConversation: jest.fn(),
    addMessageToConversation: jest.fn(),
};
const mockConvList = { conversations: [] as any[], hasLoadedConversations: true, setConversations: jest.fn() };
const mockSend = jest.fn();

jest.mock('../../context/ActiveChatContext', () => ({ useActiveChat: () => mockActiveChat }));
jest.mock('../../context/ConversationListContext', () => ({ useConversationList: () => mockConvList }));
jest.mock('../../hooks/useSendPayload', () => ({ useSendPayload: () => ({ send: mockSend }) }));
jest.mock('../../utils/projectSync', () => ({ projectSync: { post: jest.fn() } }));
jest.mock('antd', () => ({ message: { error: jest.fn() } }));
jest.mock('../../api/conversationSyncApi', () => ({
    deleteMessage: jest.fn(() => Promise.resolve({ ok: true })),
    messageLocator: jest.fn(() => ({})),
    ownerProjectId: jest.fn(() => 'p'),
}));
jest.mock('../../utils/turnAutoResume', () => ({
    ...jest.requireActual('../../utils/turnAutoResume'), AUTO_RESUME_DELAYS_MS: [10, 10],
}));
jest.mock('../../utils/chatTurnReattach', () => {
    const actual = jest.requireActual('../../utils/chatTurnReattach');
    return {
        ...actual,
        fetchChatTurnStatus: jest.fn(() => Promise.resolve(null)),
        fetchChatTurnStatuses: jest.fn(() => Promise.resolve([])),
        fetchActiveChatTurns: jest.fn(() => Promise.resolve([])),
        probeOtherTabs: jest.fn(() => Promise.resolve()),
    };
});
jest.mock('../../utils/streamBreakRecovery', () => {
    const actual = jest.requireActual('../../utils/streamBreakRecovery');
    return { ...actual, probeTurn: jest.fn(), RECOVERY_DELAYS_MS: [10, 10, 10], FALLBACK_RETRY_DELAY_MS: 10 };
});

import { message as uiMessage } from 'antd';
import { ChatTurnReattachWatcher } from '../ChatTurnReattachWatcher';
import * as recovery from '../../utils/streamBreakRecovery';
import * as reattach from '../../utils/chatTurnReattach';

const probe = recovery.probeTurn as jest.Mock;

const human = (content = 'q') => ({ role: 'human', content, _timestamp: Date.now() });
const status = (id: string, over: Record<string, unknown> = {}) => ({
    conversation_id: id, turn_id: `turn-${id}`, active: true, held: false,
    cancelled: false, error: null, started_at: Date.now() / 1000,
    finished_at: null, subscribers: 0, buffered_frames: 3, dropped_frames: 0,
    ...over,
});
const wait = (ms: number) => act(async () => {
    await new Promise(resolve => setTimeout(resolve, ms));
});

async function mount() {
    await act(async () => { render(<ChatTurnReattachWatcher />); });
    await wait(20);
}

async function breakStream(partialContent = 'half an answer', serverMessageId: string | null = null) {
    await act(async () => {
        recovery.announceStreamBroken({ conversationId: 'bg', partialContent, serverMessageId });
    });
    await wait(120);
}

const reattachSends = () => mockSend.mock.calls.map(c => c[0]).filter(o => o.reattach);

beforeEach(() => {
    jest.clearAllMocks();
    mockActiveChat.streamingConversations = new Set();
    mockActiveChat.currentConversationId = 'viewed';
    mockActiveChat.currentMessages = [human()];
    mockConvList.conversations = [{ id: 'bg', messages: [human('background q')] }];
    mockSend.mockReset().mockResolvedValue('ok');
    probe.mockReset();
    // CRA resets mock implementations between tests.
    (reattach.fetchChatTurnStatus as jest.Mock).mockResolvedValue(null);
    (reattach.fetchChatTurnStatuses as jest.Mock).mockResolvedValue([]);
    (reattach.fetchActiveChatTurns as jest.Mock).mockResolvedValue([]);
    (reattach.probeOtherTabs as jest.Mock).mockResolvedValue(undefined);
});

describe('a broken stream in a background conversation', () => {
    it('rejoins the turn the server is still running and saves no partial', async () => {
        probe.mockResolvedValue({ reachable: true, status: status('bg') });
        await mount();
        await breakStream();
        expect(reattachSends()).toEqual([expect.objectContaining({
            conversationId: 'bg', reattach: true, question: 'background q',
            isStreamingToCurrentConversation: false,
        })]);
        expect(mockActiveChat.addMessageToConversation).not.toHaveBeenCalled();
        // Marked as streaming before the send, and left for the send to release.
        expect(mockActiveChat.addStreamingConversation).toHaveBeenCalledWith('bg');
        expect(mockActiveChat.addStreamingConversation.mock.invocationCallOrder[0])
            .toBeLessThan(mockSend.mock.invocationCallOrder[0]);
        expect(mockActiveChat.removeStreamingConversation).not.toHaveBeenCalled();
    });

    it('replays a turn that finished while the connection was down', async () => {
        probe.mockResolvedValue({ reachable: true, status: status('bg', { active: false }) });
        await mount();
        await breakStream();
        expect(reattachSends()).toHaveLength(1);
        expect(mockActiveChat.addMessageToConversation).not.toHaveBeenCalled();
    });

    it('keeps probing while the server does not answer', async () => {
        probe
            .mockResolvedValueOnce({ reachable: false, status: null })
            .mockResolvedValueOnce({ reachable: true, status: status('bg') });
        await mount();
        await breakStream();
        expect(probe).toHaveBeenCalledTimes(2);
        expect(reattachSends()).toHaveLength(1);
    });

    it('saves the partial as interrupted and sends the question again when the server has no turn', async () => {
        probe.mockResolvedValue({ reachable: true, status: null });
        await mount();
        await breakStream('half an answer', 'srv-9');

        expect(reattachSends()).toEqual([]);
        expect(mockActiveChat.addMessageToConversation).toHaveBeenCalledTimes(1);
        const [saved, id, nonCurrent] = mockActiveChat.addMessageToConversation.mock.calls[0];
        expect(id).toBe('bg');
        expect(nonCurrent).toBe(true);
        expect(saved).toMatchObject({ role: 'assistant', turnStatus: 'interrupted', id: 'srv-9' });
        expect(saved.content).toContain('half an answer');
        expect(saved.content).toContain('stream-interruption-sentinel');
        // The mark held for the recovery is released...
        expect(mockActiveChat.removeStreamingConversation).toHaveBeenCalledWith('bg');
        // ...and the question goes out again, as a new turn, though the
        // conversation is not on screen.
        const resent = mockSend.mock.calls.map(c => c[0]).filter(o => !o.reattach);
        expect(resent).toEqual([expect.objectContaining({
            conversationId: 'bg', question: 'background q', isStreamingToCurrentConversation: false,
        })]);
    });

    it('gives up after the last probe goes unanswered', async () => {
        probe.mockResolvedValue({ reachable: false, status: null });
        await mount();
        await breakStream('');
        expect(probe).toHaveBeenCalledTimes(3);
        expect(reattachSends()).toEqual([]);
        expect(mockActiveChat.addMessageToConversation).not.toHaveBeenCalled();
        expect(uiMessage.error).toHaveBeenCalledTimes(1);
        expect(mockActiveChat.removeStreamingConversation).toHaveBeenCalledWith('bg');
    });

    it('leaves a finished server-started turn to the record', async () => {
        probe.mockResolvedValue({
            reachable: true, status: status('bg', { active: false, server_authored: true }) });
        await mount();
        await breakStream();
        expect(reattachSends()).toEqual([]);
        expect(mockActiveChat.addMessageToConversation).not.toHaveBeenCalled();
        expect(mockActiveChat.removeStreamingConversation).toHaveBeenCalledWith('bg');
    });

    it('releases the mark when the rejoin itself fails', async () => {
        probe.mockResolvedValue({ reachable: true, status: status('bg') });
        mockSend.mockRejectedValue(new Error('stream refused'));
        await mount();
        await breakStream();
        expect(reattachSends()).toHaveLength(1);
        expect(mockActiveChat.removeStreamingConversation).toHaveBeenCalledWith('bg');
    });
});

describe('control: no break, no recovery', () => {
    it('does nothing for a conversation whose stream did not break', async () => {
        probe.mockResolvedValue({ reachable: true, status: status('bg') });
        await mount();
        await wait(120);
        expect(probe).not.toHaveBeenCalled();
        expect(reattachSends()).toEqual([]);
    });
});
