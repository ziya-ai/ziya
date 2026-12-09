/**
 * @jest-environment jsdom
 *
 * The "Use different files in this window" line must not leave the context
 * bar while a conversation switch loads the next selection.  2026-12-09: it
 * was removed for the length of that read, so the bar lost a line and the
 * panel under it jumped up and back on every click in the chat list.
 */
import React from 'react';
import { act, render, screen } from '@testing-library/react';
import '@testing-library/jest-dom';
import { ContextOverlayChip } from '../ContextOverlayChip';
import { bindSelection, resetSelectionStateForTests } from '../../utils/conversationSelection';

jest.mock('../../context/FolderContext', () => ({
    useFolderContext: () => ({ checkedKeys: [], setCheckedKeys: jest.fn() }),
}));

const chip = (id: string | null) =>
    <ContextOverlayChip conversationId={id} text="#000" accent="#0aa" muted="#888" />;

describe('ContextOverlayChip across a conversation switch', () => {
    beforeEach(() => resetSelectionStateForTests());

    it('stays in place, disabled, until the next selection is bound', () => {
        bindSelection('a', []);
        const { rerender } = render(chip('a'));
        expect(screen.getByTestId('context-overlay-start')).toBeEnabled();   // control

        // What ConversationSelectionSync does on a switch: unbind, then read.
        act(() => bindSelection(null));
        rerender(chip('b'));
        expect(screen.getByTestId('context-overlay-start')).toBeDisabled();

        act(() => bindSelection('b', []));
        expect(screen.getByTestId('context-overlay-start')).toBeEnabled();
    });

    it('renders nothing when no selection was ever bound', () => {
        // Ephemeral mode never binds: no permanent dead line.
        const { container } = render(chip('a'));
        expect(container).toBeEmptyDOMElement();
    });

    it('renders nothing without a conversation, and forgets it was shown', () => {
        bindSelection('a', []);
        const { container, rerender } = render(chip('a'));
        expect(screen.getByTestId('context-overlay-start')).toBeInTheDocument();
        act(() => bindSelection(null));
        rerender(chip(null));
        expect(container).toBeEmptyDOMElement();
        rerender(chip('b'));
        expect(container).toBeEmptyDOMElement();
    });
});
