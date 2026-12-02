/**
 * @jest-environment jsdom
 *
 * HandoffDrawer while a draft request is in flight.
 *
 * The drawer is mounted once (HandoffDrawerHost) and switched between
 * conversations by prop.  Its `busy` state and its `reload` callback are
 * not keyed to the conversation they were started for, so a draft asked for
 * on conversation A follows the drawer to conversation B:
 *
 *   1. reopened on B while A's request runs, the drawer shows "Drafting…"
 *      for B, hides B's "Ask the model" button and disables B's editor;
 *   2. when A's draft lands, `reload(A)` overwrites B's state: the title
 *      becomes A's, the editor fills with A's draft under B's id, and
 *      "Save draft" / "Create continuation" would write A's document onto B.
 *
 * And the outcome of a request is reported only as a transient antd toast
 * (3 s at HEAD, 10 s in the working tree): a user who looked away comes
 * back to a drawer that shows nothing.  The reason must be in the drawer.
 *
 * FAIL against the current drawer.
 */
import React from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';

const mockActiveChat: any = {
    loadConversation: jest.fn(),
    currentConversationId: 'A',
    streamingConversations: new Set<string>(),
    addMessageToConversation: jest.fn(),
    addStreamingConversation: jest.fn(),
    removeStreamingConversation: jest.fn(),
    currentMessages: [],
};
jest.mock('../../context/ActiveChatContext', () => ({ useActiveChat: () => mockActiveChat }));
jest.mock('../../hooks/useSendPayload', () => ({ useSendPayload: () => ({ send: jest.fn() }) }));
jest.mock('uuid', () => ({ v4: () => 'test-uuid' }));
jest.mock('../../context/ThemeContext', () => ({ useTheme: () => ({ isDarkMode: false }) }));
jest.mock('../../context/ConversationListContext', () => ({
    useConversationList: () => ({
        conversations: [{ id: 'A', projectId: 'P' }, { id: 'B', projectId: 'P' }],
        setConversations: jest.fn(),
    }),
}));
jest.mock('../../utils/handoffDraftModel', () => ({
    DRAFT_TIER_LABELS: {}, DRAFT_TIER_ORDER: [],
    fetchModelTiers: async () => ({ tiers: [] }),
    readDraftTier: () => 'medium', writeDraftTier: () => {},
}));

// Plain functions and module state, not jest.fn implementations: CRA's jest
// config resets mock implementations before each test.
const mockToasts: { kind: string; text: string }[] = [];
jest.mock('antd', () => {
    const actual = jest.requireActual('antd');
    const R = require('react');
    return {
        ...actual,
        Drawer: ({ open, title, footer, children }: any) =>
            open ? R.createElement('div', { 'data-testid': 'drawer' }, title, children, footer) : null,
        message: {
            success: (t: string) => mockToasts.push({ kind: 'success', text: String(t) }),
            warning: (t: string) => mockToasts.push({ kind: 'warning', text: String(t) }),
            error: (t: string) => mockToasts.push({ kind: 'error', text: String(t) }),
            info: (t: string) => mockToasts.push({ kind: 'info', text: String(t) }),
        },
    };
});

// The record each conversation's handoff state reads back.  A's draft is
// set by the test once "its" request resolves.
const mockDrafts: Record<string, string | null> = { A: null, B: null };
const mockStateReads: string[] = [];
jest.mock('../../api/handoffApi', () => ({
    getHandoffState: async (id: string) => {
        mockStateReads.push(id);
        return {
            conversationId: id, title: `Title ${id}`, messageCount: 4,
            draft: mockDrafts[id] ? { document: mockDrafts[id], generatedAt: 1 } : null,
            additionalFiles: [], openBeads: [], predecessors: [],
        };
    },
    editHandoffDraft: async () => ({ ok: true }),
}));

// The draft request: resolved by the test, so the drawer can be moved
// while it is in flight.
let mockResolveDraft: ((d: any) => void) | null = null;
let mockNoDraftReason = '';
jest.mock('../../hooks/useHandoffDraftRequest', () => ({
    useHandoffDraftRequest: () => (_id: string, opts: any) => new Promise(res => {
        mockResolveDraft = (d: any) => {
            if (!d) opts?.onNoDraft?.(mockNoDraftReason);
            res(d);
        };
    }),
}));

import HandoffDrawer from '../HandoffDrawer';
// The request state is a module-level store keyed by conversation; a test
// that leaves A's request in flight must not make the next test's A busy.
import { _resetHandoffDraftStoreForTests } from '../../utils/handoffDraftStore';

const askButton = () => screen.queryByText('Ask the model to draft it')?.closest('button') ?? null;
const editor = () => document.querySelector('textarea') as HTMLTextAreaElement;
const DRAFTING = /Drafting from the full conversation context/;

beforeEach(() => {
    _resetHandoffDraftStoreForTests();
    mockToasts.length = 0;
    mockStateReads.length = 0;
    mockDrafts.A = null;
    mockDrafts.B = null;
    mockResolveDraft = null;
    mockNoDraftReason = '';
});

async function openAndAsk() {
    const view = render(<HandoffDrawer conversationId="A" onClose={() => {}} />);
    await screen.findByText('Hand off: Title A');
    fireEvent.click(askButton()!);
    expect(screen.getByText(DRAFTING)).toBeInTheDocument();     // control: A is drafting
    return view;
}

describe('HandoffDrawer: a draft in flight belongs to the conversation it was asked for', () => {
    it('reopened on another conversation, the drawer does not show that one as drafting', async () => {
        const view = await openAndAsk();
        view.rerender(<HandoffDrawer conversationId="B" onClose={() => {}} />);
        await screen.findByText('Hand off: Title B');
        expect(screen.queryByText(DRAFTING)).toBeNull();
        expect(askButton()).not.toBeNull();
        expect(editor()).not.toBeDisabled();
    });

    it("A's draft landing while B is shown does not replace B's document or title", async () => {
        const view = await openAndAsk();
        view.rerender(<HandoffDrawer conversationId="B" onClose={() => {}} />);
        await screen.findByText('Hand off: Title B');
        mockDrafts.A = '## Objective\nA was about X';
        await act(async () => { mockResolveDraft!({ document: mockDrafts.A, generatedAt: 1 }); });
        await waitFor(() => expect(mockStateReads.filter(id => id === 'A').length).toBeGreaterThanOrEqual(1));
        // Settle every pending reload.
        await act(async () => { await new Promise(r => setTimeout(r, 20)); });
        expect(screen.getByText('Hand off: Title B')).toBeInTheDocument();
        expect(screen.queryByText('Hand off: Title A')).toBeNull();
        expect(editor().value).not.toContain('A was about X');
        // A success toast under B's drawer would say B got a draft.
        expect(mockToasts.filter(t => t.kind === 'success' && /draft written/i.test(t.text))).toEqual([]);
    });

    it('the outcome of a request is shown in the drawer, not only as a toast', async () => {
        await openAndAsk();
        mockNoDraftReason = 'the model did not call handoff_write and wrote nothing';
        await act(async () => { mockResolveDraft!(null); });
        // Control: the warning path ran.
        await waitFor(() => expect(mockToasts.some(t => t.kind === 'warning')).toBe(true));
        expect(screen.queryByText(DRAFTING)).toBeNull();
        // The reason persists in the drawer body, where a user who looked
        // away during a minutes-long draft will find it.
        expect(screen.getByTestId('drawer')).toHaveTextContent(mockNoDraftReason);
    });
});
