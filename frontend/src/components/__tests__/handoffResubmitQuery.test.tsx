/**
 * @jest-environment jsdom
 *
 * Reported 2026-12-02: the prompt did not fit, the recovery card's "Continue
 * in a new conversation" was chosen, and the continuation opened at an idle
 * composer.  The question that had not been answered had to be typed again.
 *
 * End to end across the three pieces that have to meet: the real
 * ContextRecoveryCard records the question, the real HandoffDrawerHost opens
 * the real HandoffDrawer, and committing sends the question to the
 * continuation.  Asserted on what leaves the drawer: the message added to
 * the continuation and the send addressed to it.
 *
 * The first test FAILS against a drawer that only navigates.
 */
import React from 'react';
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import '@testing-library/jest-dom';

const QUESTION = 'why does the scan stall on the second project?';
const mockImage = { data: 'AAAA', mediaType: 'image/png' };
const mockMessages: any[] = [
    { role: 'human', content: 'first question', _timestamp: 1 },
    { role: 'assistant', content: 'first answer' },
    { role: 'human', content: QUESTION, _timestamp: 5, images: [mockImage] },
    { role: 'assistant', content: 'The prompt did not fit.', contextRecovery: {} },
];
const mockConversations = [{ id: 'src', projectId: 'P', messages: mockMessages }];
// Given their implementations in beforeEach: the project's runner (craco,
// on CRA's jest config) has resetMocks on, which strips one given here
// before every test.
const mockSend = jest.fn();
const mockCommit = jest.fn();
const mockActiveChat: any = {
    loadConversation: jest.fn(),
    currentConversationId: 'src',
    streamingConversations: new Set<string>(),
    addMessageToConversation: jest.fn(),
    addStreamingConversation: jest.fn(),
    removeStreamingConversation: jest.fn(),
    toggleMessageMute: jest.fn(),
};

jest.mock('../../context/ActiveChatContext', () => ({ useActiveChat: () => mockActiveChat }));
jest.mock('../../hooks/useSendPayload', () => ({ useSendPayload: () => ({ send: mockSend }) }));
jest.mock('../../context/ConversationListContext', () => ({
    useConversationList: () => ({ conversations: mockConversations, setConversations: jest.fn() }),
}));
jest.mock('../../context/FolderContext', () => ({
    useFolderContext: () => ({ setCheckedKeys: jest.fn(), removeAutoAddedFiles: jest.fn() }),
}));
jest.mock('../../context/ThemeContext', () => ({ useTheme: () => ({ isDarkMode: false }) }));
jest.mock('../../api/conversationSyncApi', () => ({ ownerProjectId: () => 'P' }));
jest.mock('../../utils/autoAddedContext', () => ({
    AUTO_CONTEXT_CHANGED: 'auto-context-changed', clearAutoContext: jest.fn(async () => undefined),
}));
jest.mock('../../utils/contextRecoveryHold', () => ({ answerRecoveryHold: jest.fn(async () => ({})) }));
jest.mock('../../hooks/useHandoffDraftRequest', () => ({
    useHandoffDraftRequest: () => () => Promise.resolve(null),
}));
jest.mock('../../api/handoffApi', () => ({
    getHandoffState: async () => ({
        title: 'T', messageCount: 4, draft: { document: '## Objective\nkeep going' },
        openBeads: [], additionalFiles: [],
    }),
    commitHandoff: (...args: any[]) => mockCommit(...args),
}));
jest.mock('../../utils/handoffDraftModel', () => ({
    DRAFT_TIER_LABELS: {}, DRAFT_TIER_ORDER: [],
    fetchModelTiers: async () => ({ tiers: [] }),
    readDraftTier: () => 'medium', writeDraftTier: jest.fn(),
}));
jest.mock('uuid', () => ({ v4: () => 'test-uuid' }));
jest.mock('antd', () => {
    const actual = jest.requireActual('antd');
    const R = require('react');
    return {
        ...actual,
        message: { success: jest.fn(), error: jest.fn(), warning: jest.fn(), info: jest.fn() },
        Drawer: ({ open, title, footer, children }: any) =>
            open ? R.createElement('div', { 'data-testid': 'drawer' }, title, children, footer) : null,
    };
});
// The card's own markup is covered by ContextRecoveryCard.test.tsx; here it
// is two buttons that hand back the choices.
jest.mock('../ContextRecoveryCardView', () => {
    const R = require('react');
    const none = { removeAutoFiles: false, removeFiles: [], muteTurns: [] };
    return {
        ContextRecoveryCardView: ({ onResume, onHandoff }: any) => R.createElement('div', null,
            R.createElement('button', { onClick: () => onHandoff(none) }, 'card-handoff'),
            R.createElement('button', { onClick: () => onResume(none) }, 'card-resume')),
    };
});

import ContextRecoveryCard from '../ContextRecoveryCard';
import HandoffDrawerHost from '../HandoffDrawerHost';
import { dispatchHandoffOpen } from '../../utils/handoffOpen';
import { clearPendingQuery, pendingQueryFor } from '../../utils/handoffResubmit';
import { fileHeavy } from '../../utils/__tests__/contextRecoveryFixture';

const mockRecord = fileHeavy();
const Page: React.FC<{ holdId?: string }> = ({ holdId }) => (
    <>
        <ContextRecoveryCard record={mockRecord} holdId={holdId} conversationId="src" messages={mockMessages} />
        <HandoffDrawerHost />
    </>
);

const commitButton = () => screen.getByRole('button', { name: /Create continuation/ });
const commit = async () => {
    await waitFor(() => expect(commitButton()).not.toBeDisabled());
    fireEvent.click(commitButton());
    await waitFor(() => expect(mockActiveChat.loadConversation).toHaveBeenCalledWith('kid'));
};
const humanAdds = () => mockActiveChat.addMessageToConversation.mock.calls
    .filter(([m]: any[]) => m.role === 'human');

beforeEach(() => {
    jest.clearAllMocks();
    mockSend.mockImplementation(() => Promise.resolve(''));
    mockCommit.mockImplementation(async () => ({
        ok: true, sourceId: 'src', handedOffTo: 'kid', child: { id: 'kid', title: 'T (2)', projectId: 'P' },
    }));
    clearPendingQuery('src');
});

it('hand off from the recovery card sends the unanswered question to the continuation', async () => {
    render(<Page />);
    fireEvent.click(screen.getByText('card-handoff'));

    // The drawer says what it will do before it does it.
    expect(await screen.findByTestId('handoff-pending-query')).toHaveTextContent(QUESTION);
    expect(screen.getByLabelText(/Send it in the continuation/)).toBeChecked();
    expect(commitButton()).toHaveTextContent('Create continuation and send');

    await commit();

    await waitFor(() => expect(mockSend).toHaveBeenCalledTimes(1));
    const sent = mockSend.mock.calls[0][0];
    expect(sent.conversationId).toBe('kid');
    expect(sent.question).toBe(QUESTION);
    expect(sent.images).toEqual([mockImage]);
    // A continuation starts empty: the question is its whole history.
    expect(sent.messages).toHaveLength(1);
    expect(sent.messages[0]).toMatchObject({ role: 'human', content: QUESTION });

    // The transcript of the continuation shows it, and the row spins.
    expect(humanAdds()).toHaveLength(1);
    const [added, target] = humanAdds()[0];
    expect(target).toBe('kid');
    expect(added).toMatchObject({ role: 'human', content: QUESTION, images: [mockImage] });
    expect(mockActiveChat.addStreamingConversation).toHaveBeenCalledWith('kid');

    // Navigation first, then the send; nothing is sent to the source.
    expect(mockActiveChat.loadConversation.mock.invocationCallOrder[0])
        .toBeLessThan(mockSend.mock.invocationCallOrder[0]);
    expect(mockCommit).toHaveBeenCalledWith('src', expect.objectContaining({ document: expect.any(String) }), 'P');
    // Spent: a second handoff of the same source does not send it again.
    expect(pendingQueryFor('src')).toBeNull();
});

it('unchecking the box creates the continuation and sends nothing', async () => {
    render(<Page />);
    fireEvent.click(screen.getByText('card-handoff'));
    fireEvent.click(await screen.findByLabelText(/Send it in the continuation/));
    expect(commitButton()).toHaveTextContent(/^Create continuation ⇢$/);

    await commit();

    expect(mockSend).not.toHaveBeenCalled();
    expect(humanAdds()).toHaveLength(0);
    expect(mockActiveChat.addStreamingConversation).not.toHaveBeenCalled();
});

it('a handoff that did not start at the recovery card sends nothing', async () => {
    render(<Page />);
    act(() => dispatchHandoffOpen('src'));
    await screen.findByTestId('handoff-section-handoff-document');
    expect(screen.queryByTestId('handoff-pending-query')).toBeNull();

    await commit();

    expect(mockSend).not.toHaveBeenCalled();
    expect(humanAdds()).toHaveLength(0);
});

it('the question survives the drawer being closed and reopened from elsewhere', async () => {
    render(<Page />);
    fireEvent.click(screen.getByText('card-handoff'));
    await screen.findByTestId('handoff-pending-query');
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByTestId('drawer')).toBeNull();

    // The token bar and the sidebar open the drawer with the id alone.
    act(() => dispatchHandoffOpen('src'));
    expect(await screen.findByTestId('handoff-pending-query')).toHaveTextContent(QUESTION);

    await commit();
    await waitFor(() => expect(mockSend).toHaveBeenCalledTimes(1));
    expect(mockSend.mock.calls[0][0]).toMatchObject({ conversationId: 'kid', question: QUESTION });
});

it('a question sent again in the source is not also sent to a continuation', async () => {
    render(<Page />);
    fireEvent.click(screen.getByText('card-handoff'));
    await screen.findByTestId('handoff-pending-query');
    // "Apply and resume" without a hold, and the banner's retry button.
    act(() => { window.dispatchEvent(new CustomEvent('retryContextError', { detail: { conversationId: 'src' } })); });

    await commit();

    expect(mockSend).not.toHaveBeenCalled();
    expect(humanAdds()).toHaveLength(0);
});

it('resuming a held turn drops the question a handoff had recorded', async () => {
    render(<Page holdId="hold-1" />);
    fireEvent.click(screen.getByText('card-handoff'));
    await screen.findByTestId('handoff-pending-query');
    expect(pendingQueryFor('src')).toMatchObject({ content: QUESTION });

    fireEvent.click(screen.getByText('card-resume'));
    await waitFor(() => expect(pendingQueryFor('src')).toBeNull());
});
