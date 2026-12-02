/**
 * @jest-environment jsdom
 *
 * Editing a message keeps its attachments editable.
 *
 * Observed 2026-11-27: editing a turn that had only an attached CSV showed an
 * empty text box.  The edit view seeded text and images from the message and
 * knew nothing of `documents`, so the chip vanished and could not be removed;
 * Save kept it (the update spreads the old message) and Submit sent an empty
 * question, which the server refuses.  The paperclip next to Save went
 * through the image-only path: a document picked with it was rejected as
 * "not an image", and with a non-vision model the button was disabled.
 */
jest.mock('../../services/modelCapabilitiesService', () => ({
    modelCapabilitiesService: {
        invalidateCache: () => {},
        getCapabilities: async () => ({ supports_vision: false }),
    },
}));
const mockSend = jest.fn(async () => '');
jest.mock('../../hooks/useSendPayload', () => ({ useSendPayload: () => ({ send: mockSend }) }));

const mockPatchMessage = jest.fn(async () => ({ ok: true, status: 200 }));
const mockRewind = jest.fn(async () => ({ ok: true, status: 200 }));
jest.mock('../../api/conversationSyncApi', () => ({
    messageLocator: (msgs: any[], i: number) => ({ messageId: msgs[i]?.id }),
    ownerProjectId: () => 'p1',
    rewindMessages: (...a: any[]) => mockRewind(...a),
    patchMessage: (...a: any[]) => mockPatchMessage(...a),
}));
jest.mock('../../utils/attachmentStore', () => ({
    persistAttachments: async (_cid: string, docs: any[]) => docs,
}));
jest.mock('../../context/ConversationListContext', () => ({
    useConversationList: () => ({ setConversations: () => {}, conversations: [] }),
}));
jest.mock('../../context/FolderContext', () => ({ useFolderContext: () => ({ checkedKeys: [] }) }));
jest.mock('../../context/ProjectContext', () => ({
    useProject: () => ({ currentProject: { id: 'p1', name: 'p1', path: '/p1' } }),
}));
jest.mock('../../context/ThemeContext', () => ({ useTheme: () => ({ isDarkMode: false }) }));

const mockReplaceMessages = jest.fn();
const CSV = { id: 'd1', filename: 'prices.csv', text: 'a;b\n1;2', type: 'csv', chars: 7 };
const mockActiveChat: any = {
    currentMessages: [],
    currentConversationId: 'conv-1',
    editingMessageIndex: 0,
    streamingConversations: new Set(),
    addMessageToConversation: () => {},
    setIsStreaming: () => {},
    addStreamingConversation: () => {},
    setStreamedContentMap: () => {},
    setEditingMessageIndex: (i: number | null) => { mockActiveChat.editingMessageIndex = i; },
    removeStreamingConversation: () => {},
    replaceMessages: (...a: any[]) => mockReplaceMessages(...a),
};
jest.mock('../../context/ActiveChatContext', () => ({ useActiveChat: () => mockActiveChat }));

import React from 'react';
import { render, fireEvent, act, screen } from '@testing-library/react';
import { EditSection } from '../EditSection';

(global as any).ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
if (!window.matchMedia) {
    (window as any).matchMedia = (q: string) => ({
        matches: false, media: q, onchange: null,
        addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {}, dispatchEvent() { return false; },
    });
}

const docOnlyTurn = (docs: any[] = [CSV]) => [
    { id: 'm1', role: 'human', content: '', documents: docs },
    { id: 'm2', role: 'assistant', content: 'reply' },
];

const button = (name: string) => screen.getByText(name).closest('button') as HTMLButtonElement;

beforeEach(() => {
    jest.clearAllMocks();
    mockActiveChat.editingMessageIndex = 0;
    mockActiveChat.currentMessages = docOnlyTurn();
});

describe('EditSection attachments', () => {
    it('shows the attached document and lets it be removed', async () => {
        render(<EditSection index={0} />);
        expect(screen.getByText('prices.csv')).toBeTruthy();
        fireEvent.click(screen.getByLabelText('delete'));
        expect(screen.queryByText('prices.csv')).toBeNull();
    });

    it('Save writes the remaining documents, not the original ones', async () => {
        mockActiveChat.currentMessages = docOnlyTurn([CSV, { ...CSV, id: 'd2', filename: 'keep.md' }]);
        render(<EditSection index={0} />);
        fireEvent.click(screen.getAllByLabelText('delete')[0]);
        await act(async () => { fireEvent.click(button('Save')); });
        expect(mockReplaceMessages).toHaveBeenCalledTimes(1);
        const updater = mockReplaceMessages.mock.calls[0][1];
        const [edited] = updater(docOnlyTurn([CSV, { ...CSV, id: 'd2', filename: 'keep.md' }]));
        expect(edited.documents.map((d: any) => d.filename)).toEqual(['keep.md']);
    });

    it('Save refuses to leave a message with nothing in it', async () => {
        render(<EditSection index={0} />);
        fireEvent.click(screen.getByLabelText('delete'));
        await act(async () => { fireEvent.click(button('Save')); });
        expect(mockReplaceMessages).not.toHaveBeenCalled();
        expect(mockPatchMessage).not.toHaveBeenCalled();
    });

    it('Submit of a documents-only turn sends the document as the question', async () => {
        render(<EditSection index={0} />);
        await act(async () => { fireEvent.click(button('Submit')); });
        expect(mockSend).toHaveBeenCalledTimes(1);
        const q: string = (mockSend.mock.calls[0] as any)[0].question;
        expect(q).toContain('**📄 prices.csv:**');
        expect(q).toContain('a;b\n1;2');
    });

    it('the paperclip takes any file and is not tied to vision support', () => {
        render(<EditSection index={0} />);
        const clip = screen.getByLabelText('paper-clip').closest('button') as HTMLButtonElement;
        expect(clip.disabled).toBe(false);
        const input = document.querySelector('input[type="file"]') as HTMLInputElement;
        expect(input).toBeTruthy();
        expect(input.hasAttribute('accept')).toBe(false);
    });
});
