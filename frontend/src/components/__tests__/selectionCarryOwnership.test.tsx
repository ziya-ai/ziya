/**
 * A new conversation must not inherit, as the user's selection, files the
 * system put in the previous conversation's context.
 *
 * Observed 2026-11-25: a conversation on its first turn held 232 files
 * (630k tokens), every one reported by context_list_files as
 * user / selection.  They were notes and scratch files written by earlier
 * conversations.
 *
 * Path: a conversation writes a file; the server tags it auto on that
 * record and the tab ticks it in the tree.  ConversationSelectionSync
 * excluded system-owned files from what a new conversation starts with, but
 * only those on the record when the conversation was OPENED.  A file written
 * afterwards was carried, sent as the new conversation's selection on its
 * first turn, and stored there with no owner tag: the user's.  Each
 * conversation passed on its predecessor's files plus its own.
 *
 * These mount the real component and assert on what it checks in the tree
 * and binds as the next conversation's selection.
 */
import React from 'react';
import { render, act } from '@testing-library/react';

const mockState: any = {};
jest.mock('../../context/FolderContext', () => ({ useFolderContext: () => mockState.folder }));
jest.mock('../../context/ActiveChatContext', () => ({
    useActiveChatOptional: () => ({ currentConversationId: mockState.cid }),
}));
jest.mock('../../context/ProjectContext', () => ({
    useProjectOptional: () => ({ currentProject: { id: 'p' } }),
}));
jest.mock('../../context/ConfigContext', () => ({ useConfig: () => ({ isEphemeralMode: false }) }));

// eslint-disable-next-line import/first
import { ConversationSelectionSync } from '../ConversationSelectionSync';
// eslint-disable-next-line import/first
import { boundSelection, resetSelectionStateForTests, syncedSelection } from '../../utils/conversationSelection';

const setCheckedKeys = jest.fn();
const show = (cid: string, checked: string[], autoAdded: string[] = []) => {
    mockState.cid = cid;
    mockState.folder = {
        checkedKeys: checked, setCheckedKeys, isSwitchingProject: false,
        autoAddedFiles: new Set(autoAdded),
    };
};
const flush = async () => { await act(async () => { await new Promise(r => setTimeout(r, 0)); }); };
const backendAdded = (path: string, reason = 'auto_context_write') => act(() => {
    window.dispatchEvent(new CustomEvent('syncContextFromBackend', {
        detail: { addedFiles: [path], removedFiles: [], reason },
    }));
});

beforeEach(() => {
    resetSelectionStateForTests();
    setCheckedKeys.mockClear();
    // Conversation A has a stored selection; B has no record yet.
    (global as any).fetch = jest.fn((url: string) => Promise.resolve(
        /\/chats\/A\/selection/.test(url)
            ? { ok: true, json: () => Promise.resolve({ selection: ['u.py'], record: [], shown: ['u.py'] }) }
            : { ok: false, status: 404, json: () => Promise.resolve({}) }));
});

const openA = async () => {
    show('A', ['u.py']);
    const utils = render(<ConversationSelectionSync />);
    await flush();
    expect(boundSelection()).toBe('A');
    return utils;
};

describe('files the system added are not carried into a new conversation', () => {
    it('drops a file the conversation wrote after it was opened', async () => {
        const { rerender } = await openA();
        backendAdded('notes.md');
        show('A', ['u.py', 'notes.md']);
        rerender(<ConversationSelectionSync />);

        show('B', ['u.py', 'notes.md']);
        rerender(<ConversationSelectionSync />);
        await flush();

        expect(boundSelection()).toBe('B');
        expect(syncedSelection()).toEqual(['u.py']);
        expect(setCheckedKeys).toHaveBeenLastCalledWith(['u.py']);
    });

    it('drops a file the model added with context_add_file', async () => {
        const { rerender } = await openA();
        backendAdded('lib.py', 'model_context_management');
        show('A', ['u.py', 'lib.py']);
        rerender(<ConversationSelectionSync />);

        show('B', ['u.py', 'lib.py']);
        rerender(<ConversationSelectionSync />);
        await flush();

        expect(syncedSelection()).toEqual(['u.py']);
    });

    it("drops a file on the tab's auto-added list (diff-context adds)", async () => {
        const { rerender } = await openA();
        show('A', ['u.py', 'dep.py'], ['dep.py']);
        rerender(<ConversationSelectionSync />);

        show('B', ['u.py', 'dep.py'], ['dep.py']);
        rerender(<ConversationSelectionSync />);
        await flush();

        expect(syncedSelection()).toEqual(['u.py']);
    });

    it('keeps a file the user had checked before the conversation wrote it', async () => {
        show('A', ['u.py', 'mine.md']);
        (global as any).fetch = jest.fn((url: string) => Promise.resolve(
            /\/chats\/A\/selection/.test(url)
                ? { ok: true, json: () => Promise.resolve({ selection: ['u.py', 'mine.md'], record: [], shown: ['u.py', 'mine.md'] }) }
                : { ok: false, status: 404, json: () => Promise.resolve({}) }));
        const { rerender } = render(<ConversationSelectionSync />);
        await flush();
        backendAdded('mine.md');

        show('B', ['u.py', 'mine.md']);
        rerender(<ConversationSelectionSync />);
        await flush();

        expect(boundSelection()).toBe('B');
        expect(syncedSelection()).toEqual(['u.py', 'mine.md']);
    });
});
