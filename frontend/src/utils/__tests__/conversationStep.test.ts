/**
 * Cmd/Ctrl+←/→ steps through conversations in side-panel order, and
 * Cmd/Ctrl+T starts a conversation in full-screen view.  Pure helpers;
 * the wiring is checked in components/__tests__/fullscreenDrawer.test.tsx.
 */
import {
    allConversationIds,
    conversationStepKey,
    isNewConversationKey,
    listedConversationIds,
    stepConversationId,
    typingInProgress,
} from '../conversationStep';

const key = (k: string, mods: Partial<Record<'metaKey' | 'ctrlKey' | 'shiftKey' | 'altKey', boolean>> = {}) =>
    ({ key: k, metaKey: false, ctrlKey: false, shiftKey: false, altKey: false, ...mods });

describe('conversationStepKey', () => {
    it('is Cmd+arrow on macOS and Ctrl+arrow elsewhere', () => {
        expect(conversationStepKey(key('ArrowRight', { metaKey: true }), true)).toBe(1);
        expect(conversationStepKey(key('ArrowLeft', { metaKey: true }), true)).toBe(-1);
        expect(conversationStepKey(key('ArrowRight', { ctrlKey: true }), false)).toBe(1);
        expect(conversationStepKey(key('ArrowLeft', { ctrlKey: true }), false)).toBe(-1);
    });

    it('ignores the other platform\'s modifier, extra modifiers and other keys', () => {
        expect(conversationStepKey(key('ArrowRight', { ctrlKey: true }), true)).toBe(0);
        expect(conversationStepKey(key('ArrowRight', { metaKey: true }), false)).toBe(0);
        expect(conversationStepKey(key('ArrowRight'), true)).toBe(0);
        expect(conversationStepKey(key('ArrowRight', { metaKey: true, shiftKey: true }), true)).toBe(0);
        expect(conversationStepKey(key('ArrowRight', { metaKey: true, altKey: true }), true)).toBe(0);
        // ⌘↑ / ⌘↓ stay the jump-to-top / bottom keys.
        expect(conversationStepKey(key('ArrowUp', { metaKey: true }), true)).toBe(0);
    });
});

describe('isNewConversationKey', () => {
    it('is the platform\'s new-tab chord', () => {
        expect(isNewConversationKey(key('t', { metaKey: true }), true)).toBe(true);
        expect(isNewConversationKey(key('T', { ctrlKey: true }), false)).toBe(true);
        expect(isNewConversationKey(key('t', { ctrlKey: true }), true)).toBe(false);
        expect(isNewConversationKey(key('t', { metaKey: true, shiftKey: true }), true)).toBe(false);
        expect(isNewConversationKey(key('t'), true)).toBe(false);
        expect(isNewConversationKey(key('r', { metaKey: true }), true)).toBe(false);
    });
});

const conv = (id: string, children?: any[]) => ({ id, conversation: { id }, children });
const folder = (id: string, children: any[]) => ({ id, folder: { id }, children });
const row = (node: any, isFolder = false) => ({ isFolder, node });

describe('conversation order', () => {
    it('listedConversationIds keeps conversation rows, in order, and drops folders and the divider', () => {
        const rows = [
            row(folder('f1', []), true), row(conv('a')), row(conv('a-fork')),
            { isDivider: true, isFolder: false, node: null }, row(conv('b')),
        ];
        expect(listedConversationIds(rows)).toEqual(['a', 'a-fork', 'b']);
    });

    it('allConversationIds walks every folder, open or not, and survives a cycle', () => {
        const a = conv('a', [conv('a-fork')]);
        const loop: any = folder('f2', []);
        loop.children.push(conv('c'), loop);
        expect(allConversationIds([folder('f1', [a]), loop, conv('b')])).toEqual(['a', 'a-fork', 'c', 'b']);
    });
});

describe('stepConversationId', () => {
    const visible = ['a', 'b', 'c'];
    const all = ['a', 'hidden', 'b', 'c'];

    it('moves one row and stops at either end', () => {
        expect(stepConversationId(visible, all, 'b', 1)).toBe('c');
        expect(stepConversationId(visible, all, 'b', -1)).toBe('a');
        expect(stepConversationId(visible, all, 'c', 1)).toBeNull();
        expect(stepConversationId(visible, all, 'a', -1)).toBeNull();
    });

    it('steps from a conversation in a collapsed folder by the full order', () => {
        expect(stepConversationId(visible, all, 'hidden', 1)).toBe('b');
        expect(stepConversationId(visible, all, 'hidden', -1)).toBe('a');
    });

    it('with no current conversation in either list, starts at the near end', () => {
        expect(stepConversationId(visible, all, 'gone', 1)).toBe('a');
        expect(stepConversationId(visible, all, null, -1)).toBe('c');
        expect(stepConversationId([], [], 'a', 1)).toBeNull();
    });
});

describe('typingInProgress', () => {
    it('is true only for a text field that holds text', () => {
        const input = document.createElement('input');
        const editor = document.createElement('div');
        editor.setAttribute('contenteditable', 'true');
        const plain = document.createElement('div');
        document.body.append(input, editor, plain);

        expect(typingInProgress(plain)).toBe(false);
        expect(typingInProgress(input)).toBe(false);
        expect(typingInProgress(editor)).toBe(false);
        input.value = 'draft';
        editor.textContent = 'draft';
        expect(typingInProgress(input)).toBe(true);
        expect(typingInProgress(editor)).toBe(true);
        expect(typingInProgress(null)).toBe(false);
    });
});
