/**
 * ChatTurnReattachWatcher sends a failed turn's question again on its own
 * (utils/turnAutoResume.ts), for a conversation that is NOT on screen.
 *
 * Renders the real component through mocked context modules.  The server
 * probe and the delays are mocked; the decisions are the real ones.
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
const mockConvList = {
    conversations: [] as any[], hasLoadedConversations: true, setConversations: jest.fn(),
};
const mockSend = jest.fn();

jest.mock('../../context/ActiveChatContext', () => ({ useActiveChat: () => mockActiveChat }));
jest.mock('../../context/ConversationListContext', () => ({ useConversationList: () => mockConvList }));
jest.mock('../../hooks/useSendPayload', () => ({ useSendPayload: () => ({ send: mockSend }) }));
jest.mock('../../utils/projectSync', () => ({ projectSync: { post: jest.fn() } }));
jest.mock('antd', () => ({ message: { error: jest.fn() } }));
jest.mock('../../api/conversationSyncApi', () => ({
    deleteMessage: jest.fn(),
    messageLocator: jest.fn((_msgs: any[], i: number) => ({ index: i })),
    ownerProjectId: jest.fn(() => 'proj'),
}));
jest.mock('../../utils/chatTurnReattach', () => ({
    ...jest.requireActual('../../utils/chatTurnReattach'),
    fetchChatTurnStatus: jest.fn(),
    fetchChatTurnStatuses: jest.fn(),
    fetchActiveChatTurns: jest.fn(),
    probeOtherTabs: jest.fn(),
}));
jest.mock('../../utils/streamBreakRecovery', () => ({
    ...jest.requireActual('../../utils/streamBreakRecovery'), probeTurn: jest.fn(),
}));
jest.mock('../../utils/turnAutoResume', () => ({
    ...jest.requireActual('../../utils/turnAutoResume'), AUTO_RESUME_DELAYS_MS: [10, 10],
}));

import { ChatTurnReattachWatcher } from '../ChatTurnReattachWatcher';
import * as reattach from '../../utils/chatTurnReattach';
import * as recovery from '../../utils/streamBreakRecovery';
import * as syncApi from '../../api/conversationSyncApi';
import { announceTurnFailed } from '../../utils/turnAutoResume';

const probe = recovery.probeTurn as jest.Mock;
const deleteMessage = syncApi.deleteMessage as jest.Mock;

const human = (content = 'background q') => ({ id: 'h1', role: 'human', content, _timestamp: 1 });
const banner = { id: 'b1', role: 'assistant', content: '<div class="connection-error-banner">', turnStatus: 'error' };
const partial = { id: 'p1', role: 'assistant', content: 'half', turnStatus: 'error' };
const status = (over: Record<string, unknown> = {}) => ({
    conversation_id: 'bg', turn_id: 't', active: false, held: false, cancelled: false, error: null,
    started_at: 1, finished_at: 2, subscribers: 0, buffered_frames: 0, dropped_frames: 0,
    end_reason: 'completed', ...over,
});
const wait = (ms: number) => act(async () => {
    await new Promise(resolve => setTimeout(resolve, ms));
});
async function mount() {
    await act(async () => { render(<ChatTurnReattachWatcher />); });
    await wait(20);
}
async function fail(cause: any = 'connection_error') {
    await act(async () => { announceTurnFailed({ conversationId: 'bg', cause }); });
    await wait(100);
}
const sends = () => mockSend.mock.calls.map(c => c[0]);

beforeEach(() => {
    jest.clearAllMocks();
    mockActiveChat.streamingConversations = new Set();
    mockActiveChat.currentConversationId = 'viewed';
    mockActiveChat.currentMessages = [{ role: 'human', content: 'viewed q', _timestamp: 1 }];
    mockConvList.conversations = [{ id: 'bg', messages: [human(), partial, banner] }];
    mockConvList.setConversations = jest.fn();
    mockSend.mockReset().mockResolvedValue('ok');
    probe.mockReset().mockResolvedValue({ reachable: true, status: status() });
    deleteMessage.mockReset().mockResolvedValue({ ok: true });
    (syncApi.messageLocator as jest.Mock).mockImplementation((_m: any[], i: number) => ({ index: i }));
    (syncApi.ownerProjectId as jest.Mock).mockReturnValue('proj');
    (reattach.fetchChatTurnStatus as jest.Mock).mockResolvedValue(null);
    (reattach.fetchChatTurnStatuses as jest.Mock).mockResolvedValue([]);
    (reattach.fetchActiveChatTurns as jest.Mock).mockResolvedValue([]);
    (reattach.probeOtherTabs as jest.Mock).mockResolvedValue(undefined);
});

describe('a connection error in a background conversation', () => {
    it('removes the failed attempt and sends the question again as a new turn', async () => {
        await mount();
        await fail();
        expect(sends()).toEqual([expect.objectContaining({
            conversationId: 'bg', question: 'background q', isStreamingToCurrentConversation: false,
        })]);
        expect(sends()[0].reattach).toBeUndefined();
        expect(sends()[0].messages).toEqual([human()]);
        // Removed on the server, by position in the stored transcript...
        expect(deleteMessage.mock.calls.map(c => [c[0], c[1], c[2]])).toEqual([
            ['proj', 'bg', { index: 1 }], ['proj', 'bg', { index: 2 }],
        ]);
        // ...and in state, with the stale mark cleared.
        const update = mockConvList.setConversations.mock.calls[0][0];
        const [next] = update(mockConvList.conversations);
        expect(next.messages).toEqual([human()]);
        expect(next.hasUnreadResponse).toBe(false);
        // Marked as working before the send.
        expect(mockActiveChat.addStreamingConversation).toHaveBeenCalledWith('bg');
        expect(mockActiveChat.addStreamingConversation.mock.invocationCallOrder[0])
            .toBeLessThan(mockSend.mock.invocationCallOrder[0]);
    });

    it('stops after the attempt limit for the same question', async () => {
        await mount();
        await fail();
        await fail();
        await fail();
        expect(sends()).toHaveLength(2);
    });

    it('releases the mark when the re-send itself fails', async () => {
        mockSend.mockRejectedValue(new Error('refused'));
        await mount();
        await fail();
        expect(sends()).toHaveLength(1);
        expect(mockActiveChat.removeStreamingConversation).toHaveBeenCalledWith('bg');
    });
});

describe('not sent again', () => {
    const cases: Array<[string, () => void, string]> = [
        ['a conversation held as a shell', () => { mockConvList.conversations[0]._isShell = true; }, 'connection_error'],
        ['a conversation that is streaming', () => { mockActiveChat.streamingConversations = new Set(['bg']); }, 'connection_error'],
        ['a turn the server is running', () => { probe.mockResolvedValue({ reachable: true, status: status({ active: true }) }); }, 'connection_error'],
        ['a server-started turn', () => { probe.mockResolvedValue({ reachable: true, status: status({ server_authored: true }) }); }, 'connection_error'],
        ['an unreachable server', () => { probe.mockResolvedValue({ reachable: false, status: null }); }, 'connection_error'],
        ['a turn that left a finished answer', () => {
            mockConvList.conversations[0].messages = [human(), { role: 'assistant', content: 'done', turnStatus: 'complete' }];
        }, 'connection_error'],
        ['a turn the user stopped', () => {
            probe.mockResolvedValue({ reachable: true, status: status({ end_reason: 'stopped' }) });
        }, 'stream_end'],
    ];
    it.each(cases)('%s', async (_name, arrange, cause) => {
        arrange();
        await mount();
        await fail(cause);
        expect(sends()).toEqual([]);
        expect(deleteMessage).not.toHaveBeenCalled();
        expect(mockConvList.setConversations).not.toHaveBeenCalled();
    });

    it('control: a turn the relay ended for lack of a viewer is sent again', async () => {
        probe.mockResolvedValue({ reachable: true, status: status({ end_reason: 'unwatched' }) });
        mockConvList.conversations[0].messages = [human(), { ...partial, turnStatus: 'interrupted' }];
        await mount();
        await fail('stream_end');
        expect(sends()).toHaveLength(1);
    });
});
