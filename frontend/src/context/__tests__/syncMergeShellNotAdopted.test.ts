/**
 * The server-sync merge restores messages this tab holds in React state onto
 * a record read back from IndexedDB as a shell, and clears the shell markers
 * when it does.  That is only right when the copy in state is a body.  A
 * SHELL in state with a newer _version passed the same test: its two blank
 * messages were adopted and `_isShell` was deleted, leaving a record with no
 * bodies that every `!_isShell` write filter lets through.  The page-death
 * report of 2026-12-19 showed ~1,564 conversations in that state in one tab
 * (chat.full 452 -> 2080 while chat.loaded rose by 64 and chat.textKB by 5 MB).
 *
 * Static, like the other wiring tests here: the merge is inline in
 * ChatContext's sync closure and needs the whole provider to run.  The
 * condition is cut out of the source and evaluated, so the test follows the
 * expression and not its formatting.
 */
import * as fs from 'fs';
import * as path from 'path';

const src = fs.readFileSync(path.resolve(__dirname, '..', 'ChatContext.tsx'), 'utf8');

/** The `if (...)` that decides whether in-memory messages are adopted. */
function adoptCondition(): string {
    const anchor = src.indexOf('const inMemoryIsNewer =');
    expect(anchor).toBeGreaterThan(-1);
    const start = src.indexOf('if (inMemory &&', anchor);
    expect(start).toBeGreaterThan(anchor);
    const end = src.indexOf('mc.messages = inMemory.messages;', start);
    expect(end).toBeGreaterThan(start);
    // The clear of the marker belongs to this branch.
    expect(src.indexOf('delete (mc as any)._isShell;', end)).toBeGreaterThan(end);
    const cond = src.slice(start + 'if '.length, end).trim();
    expect(cond.endsWith('{')).toBe(true);
    return cond.slice(0, -1).trim().replace(/\(inMemory as any\)/g, 'inMemory');
}

interface Case {
    inMemory: { _isShell?: boolean; messages: unknown[]; _version: number } | undefined;
    mcMsgCount: number;
    mcVersion: number;
    isActive?: boolean;
}

function adopts(c: Case): boolean {
    const inMemoryCount = c.inMemory?.messages?.length || 0;
    const inMemoryIsNewer = (c.inMemory?._version || 0) > c.mcVersion;
    // eslint-disable-next-line no-new-func
    const fn = new Function(
        'inMemory', 'inMemoryCount', 'mcMsgCount', 'isActive', 'inMemoryIsNewer',
        `return !!${adoptCondition()};`);
    return fn(c.inMemory, inMemoryCount, c.mcMsgCount, !!c.isActive, inMemoryIsNewer);
}

const blank = (n: number) => Array.from({ length: n }, () => ({ content: '' }));

describe('sync merge: in-memory messages restored onto an IDB shell', () => {
    it('a newer in-memory SHELL is not adopted (its marker would be cleared with no body)', () => {
        expect(adopts({
            inMemory: { _isShell: true, messages: blank(2), _version: 200 },
            mcMsgCount: 40, mcVersion: 100,
        })).toBe(false);
    });

    it('nor is a shell of the conversation on screen', () => {
        expect(adopts({
            inMemory: { _isShell: true, messages: blank(2), _version: 100 },
            mcMsgCount: 2, mcVersion: 100, isActive: true,
        })).toBe(false);
    });

    // The paths the branch exists for still run.
    it('a newer in-memory body is adopted', () => {
        expect(adopts({
            inMemory: { messages: blank(40), _version: 200 },
            mcMsgCount: 40, mcVersion: 100,
        })).toBe(true);
    });

    it('a longer in-memory body is adopted at an equal version', () => {
        expect(adopts({
            inMemory: { messages: blank(42), _version: 100 },
            mcMsgCount: 40, mcVersion: 100,
        })).toBe(true);
    });

    it('an older, shorter in-memory body is not', () => {
        expect(adopts({
            inMemory: { messages: blank(10), _version: 50 },
            mcMsgCount: 40, mcVersion: 100,
        })).toBe(false);
    });

    it('nothing in memory adopts nothing', () => {
        expect(adopts({ inMemory: undefined, mcMsgCount: 40, mcVersion: 100 })).toBe(false);
    });
});
