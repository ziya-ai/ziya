/**
 * A stripped shell of a one- or two-message conversation is not a body.
 *
 * stripToShell keeps the first and last message of a record and blanks
 * their content.  For a conversation of one or two messages the stripped
 * array is as long as the record, so it met its own _fullMessageCount and
 * isKnownCompleteShell called it complete.  ChatContext's SHELL_GUARD then
 * did not arm: the next message was appended to the blank placeholders, the
 * shell markers were cleared, and the result was saved to IndexedDB as the
 * conversation.  From then on the conversation opens with empty messages
 * where its first one or two were, and nothing re-reads them: the record is
 * no longer a shell.
 *
 * The conversations this hits are the short ones something else writes to:
 * a chat_spawn child built from a handoff document starts as the document
 * and the instruction (two messages), and its answer arrives through
 * addMessageToConversation in whichever tab is attached to the turn.  The
 * blanked first message is the one that links back to the parent.
 *
 * Arming the guard is half of it.  Recovery compared the stored copy's
 * length with the local length, so a stored two-message record was not
 * adopted over two blank placeholders and the append landed on the blanks
 * anyway.  The local count is therefore heldBodyCount: 0 for an array that
 * holds no text.
 *
 * The server copy is not damaged (bulk-sync never changes a message's
 * content).
 *
 * Every half is the real function: db.ts builds every shell with
 * stripToShell, ChatContext arms on isKnownCompleteShell and recovers with
 * recoverShellMessages.
 */
import * as fs from 'fs';
import * as path from 'path';
import { stripToShell } from '../conversationShell';
import * as recovery from '../shellRecovery';
import { isKnownCompleteShell, recoverShellMessages } from '../shellRecovery';

// Read through the namespace so that, before heldBodyCount exists, each
// test that needs it fails on its own instead of the file failing to load.
const heldBodyCount = (messages: any): number => (recovery as any).heldBodyCount(messages);

/** The condition ChatContext's SHELL_GUARD arms on. */
const guardArms = (conv: any): boolean =>
    !!(conv && conv._isShell && !isKnownCompleteShell(conv));

const stored = (n: number) => ({
    id: 'c1', title: 'Child', _version: 7, projectId: 'p1',
    messages: Array.from({ length: n }, (_, i) => ({
        id: `m${i}`, role: i % 2 === 0 ? 'human' : 'assistant',
        content: `text of message ${i}`, _timestamp: 1000 + i,
    })),
});

describe('a stripped short conversation', () => {
    it.each([1, 2])('of %i message(s) really is a shell that meets its own count', (n) => {
        // The shape the defect depends on; if stripToShell stops producing
        // it, the assertions below would pass without testing anything.
        const shell: any = stripToShell(stored(n));
        expect(shell._isShell).toBe(true);
        expect(shell._fullMessageCount).toBe(n);
        expect(shell.messages).toHaveLength(n);
        expect(shell.messages.every((m: any) => m.content === '')).toBe(true);
    });

    it.each([1, 2])('of %i message(s) is not known complete', (n) => {
        expect(isKnownCompleteShell(stripToShell(stored(n)) as any)).toBe(false);
    });

    it.each([1, 2])('of %i message(s) arms SHELL_GUARD, so an append recovers the body first', (n) => {
        expect(guardArms(stripToShell(stored(n)))).toBe(true);
    });

    it('still arms for a longer conversation, as before', () => {
        expect(guardArms(stripToShell(stored(40)))).toBe(true);
    });
});

describe('a record that holds its text', () => {
    it('is complete when it meets its count', () => {
        const full = stored(2);
        expect(isKnownCompleteShell({ ...full, _fullMessageCount: 2 } as any)).toBe(true);
    });

    it('is complete when only some messages have no text (an image-only message)', () => {
        const full = stored(3);
        full.messages[0].content = '';
        expect(isKnownCompleteShell({ ...full, _fullMessageCount: 3 } as any)).toBe(true);
    });
});

describe('heldBodyCount', () => {
    it('is 0 for blank placeholders, whatever their number', () => {
        expect(heldBodyCount((stripToShell(stored(2)) as any).messages)).toBe(0);
        expect(heldBodyCount((stripToShell(stored(40)) as any).messages)).toBe(0);
    });

    it('is the length of an array that holds text', () => {
        expect(heldBodyCount(stored(5).messages)).toBe(5);
        const mixed = stored(3);
        mixed.messages[1].content = '';
        expect(heldBodyCount(mixed.messages)).toBe(3);
    });

    it('is 0 for nothing', () => {
        expect(heldBodyCount([])).toBe(0);
        expect(heldBodyCount(null)).toBe(0);
        expect(heldBodyCount(undefined)).toBe(0);
    });
});

describe('recovering a stripped two-message conversation', () => {
    const record = stored(2);
    const shell: any = stripToShell(record);
    const deps = (idb: any, server: any) => ({
        getIdbRecord: async () => idb,
        getServerChat: async () => server,
    });

    it('adopts the stored copy of the same length', async () => {
        const outcome = await recoverShellMessages(
            'c1', 'p1', heldBodyCount(shell.messages), deps(record, record));
        expect(outcome).toEqual({ action: 'adopt', messages: record.messages, source: 'idb' });
    });

    it('adopts the server copy when nothing is stored locally', async () => {
        const outcome = await recoverShellMessages(
            'c1', 'p1', heldBodyCount(shell.messages), deps(null, record));
        expect(outcome).toEqual({ action: 'adopt', messages: record.messages, source: 'server' });
    });

    it('counted by length, neither copy is adopted and the blanks are appended to', async () => {
        // What the caller did before: the reason the count is not the length.
        const outcome = await recoverShellMessages(
            'c1', 'p1', shell.messages.length, deps(record, record));
        expect(outcome.action).toBe('apply-local');
    });
});

describe('ChatContext wiring', () => {
    const SRC = fs.readFileSync(
        path.join(__dirname, '..', '..', 'context', 'ChatContext.tsx'), 'utf8');

    it('gives recovery the held count, not the array length', () => {
        const start = SRC.indexOf('SHELL_GUARD: addMessage called on shell conversation');
        const end = SRC.indexOf('recoverShellMessages(conversationId', start);
        expect(start).toBeGreaterThan(0);
        expect(end).toBeGreaterThan(start);
        const guard = SRC.slice(start, end);
        expect(guard).toContain('const localCount = heldBodyCount(existingConversation.messages);');
        expect(guard).not.toContain('existingConversation.messages.length;');
        expect(SRC).toMatch(/import \{[^}]*\bheldBodyCount\b[^}]*\} from '\.\.\/utils\/shellRecovery'/);
    });
});
