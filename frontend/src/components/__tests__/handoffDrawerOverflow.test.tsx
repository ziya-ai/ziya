/**
 * @jest-environment jsdom
 *
 * HandoffDrawer with many open threads and a large working set.
 *
 * 2026-11-22: the document section was the only one allowed to shrink
 * (flex 1 1 auto, min-height 0) while the textarea inside it kept a 10-row
 * floor.  With ~15 open beads and ~40 working-set files the fixed sections
 * took the whole drawer, the document section collapsed to its label, and
 * the textarea overflowed it: the "Open threads" list was drawn on top of
 * the document text.
 *
 * jsdom does no layout, so this pins the style contract that prevents it:
 * the document section does not shrink below its content, and the two
 * unbounded lists are capped and scroll inside themselves.
 * FAILS against the drawer with the shrinking section and uncapped lists.
 */
import React from 'react';
import { render, screen } from '@testing-library/react';
import '@testing-library/jest-dom';

const mockActiveChat: any = {
    loadConversation: jest.fn(),
    currentConversationId: 'c1',
    streamingConversations: new Set<string>(),
    addMessageToConversation: jest.fn(),
    addStreamingConversation: jest.fn(),
    removeStreamingConversation: jest.fn(),
};
jest.mock('../../context/ActiveChatContext', () => ({ useActiveChat: () => mockActiveChat }));
jest.mock('../../hooks/useSendPayload', () => ({ useSendPayload: () => ({ send: jest.fn() }) }));
jest.mock('uuid', () => ({ v4: () => 'test-uuid' }));
jest.mock('antd', () => {
    const actual = jest.requireActual('antd');
    const R = require('react');
    return {
        ...actual,
        Drawer: ({ open, title, footer, children }: any) =>
            open ? R.createElement('div', null, title, children, footer) : null,
    };
});
jest.mock('../../context/ConversationListContext', () => ({
    useConversationList: () => ({ conversations: [{ id: 'c1', projectId: 'P' }], setConversations: jest.fn() }),
}));
jest.mock('../../context/ThemeContext', () => ({ useTheme: () => ({ isDarkMode: false }) }));
jest.mock('../../hooks/useHandoffDraftRequest', () => ({
    useHandoffDraftRequest: () => () => Promise.resolve(null),
}));
const mockBeads = Array.from({ length: 15 }, (_, i) => ({ id: `b${i}`, content: `thread ${i}`, status: i === 11 ? 'active' : 'parked' }));
const mockFiles = Array.from({ length: 40 }, (_, i) => `ho_1120/dir${i}/NOTES.md`);
jest.mock('../../api/handoffApi', () => ({
    getHandoffState: async () => ({
        title: 'T', messageCount: 400, draft: { document: '## Objective\nlong' },
        handoff: { sourceId: 's0' }, openBeads: mockBeads, additionalFiles: mockFiles,
    }),
}));
jest.mock('../../utils/handoffDraftModel', () => ({
    DRAFT_TIER_LABELS: {}, DRAFT_TIER_ORDER: [],
    fetchModelTiers: async () => ({ tiers: [] }),
    readDraftTier: () => 'medium', writeDraftTier: jest.fn(),
}));

import HandoffDrawer from '../HandoffDrawer';

const px = (v: string) => parseInt(v, 10);

it('caps the open-threads list and scrolls it, with every bead still rendered', async () => {
    render(<HandoffDrawer conversationId="c1" onClose={() => {}} />);
    const list = await screen.findByTestId('handoff-open-threads');
    expect(list.querySelectorAll('li')).toHaveLength(mockBeads.length);
    expect(screen.getByText('thread 14')).toBeInTheDocument();
    expect(px(list.style.maxHeight)).toBeGreaterThan(0);
    expect(list.style.overflowY).toBe('auto');
});

it('caps the working set and scrolls it, with every file still rendered', async () => {
    render(<HandoffDrawer conversationId="c1" onClose={() => {}} />);
    const set = await screen.findByTestId('handoff-working-set');
    expect(set.querySelectorAll('.ant-tag')).toHaveLength(mockFiles.length);
    expect(px(set.style.maxHeight)).toBeGreaterThan(0);
    expect(set.style.overflowY).toBe('auto');
});

it('the document section never shrinks below its editor; the capped sections do not shrink either', async () => {
    render(<HandoffDrawer conversationId="c1" onClose={() => {}} />);
    const doc = await screen.findByTestId('handoff-section-handoff-document');
    // Grows into spare height, but its content (label + 10-row editor) is a floor.
    expect(doc.style.flexGrow).toBe('1');
    expect(doc.style.flexShrink).toBe('0');
    const editor = doc.querySelector('textarea')!;
    expect(editor.style.minHeight).not.toBe('');
    for (const id of ['handoff-section-open-threads', 'handoff-section-working-set']) {
        expect(screen.getByTestId(id).style.flexShrink).toBe('0');
    }
});
