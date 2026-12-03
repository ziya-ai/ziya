/**
 * A cache write that never settles must not hold the cross-tab write lock
 * for good, keep a new conversation off screen or stop the server push.
 *
 * Reported 2026-12-02: one tab held `ziya-db-write` with 15 writes queued
 * behind it.  startNewChat awaited its save before showing the
 * conversation, and the fast path scheduled the server push only after the
 * IndexedDB write, so the tab stopped accepting new conversations and
 * nothing it produced reached the server.
 */
import * as fs from 'fs';
import * as path from 'path';
import { db } from '../db';

jest.mock('uuid', () => ({ v4: () => 'test-id' }));
jest.mock('antd', () => ({
    message: { success: jest.fn(), loading: jest.fn(), error: jest.fn(), destroy: jest.fn() },
}));
jest.mock('../emergencyRecovery', () => ({ performEmergencyRecovery: jest.fn() }));

const conv = (id: string): any => ({
    id, title: id, messages: [{ id: `${id}-m`, role: 'human', content: 'x' }],
});
const flush = async () => {
    for (let i = 0; i < 40; i++) await Promise.resolve();
};

/** One exclusive lock with a FIFO queue, as an exclusive Web Lock behaves. */
function fakeLocks() {
    let held = false;
    const queue: Array<() => void> = [];
    const pump = () => { if (!held && queue.length) queue.shift()!(); };
    return {
        request: (_name: string, a: any, b?: any) => {
            const callback = b || a;
            return new Promise((resolve, reject) => {
                queue.push(() => {
                    held = true;
                    Promise.resolve().then(() => callback({})).then(resolve, reject)
                        .then(() => { held = false; pump(); });
                });
                pump();
            });
        },
    };
}

describe('the write lock cannot be held for good by a small write', () => {
    let originalDb: typeof db.db;
    let originalLocks: PropertyDescriptor | undefined;
    let txs: any[];
    const fakeDb = () => ({
        objectStoreNames: { contains: () => true },
        close: jest.fn(),
        transaction: jest.fn(() => {
            const tx: any = { error: null, objectStore: () => ({ get: () => ({}), put: jest.fn() }) };
            txs.push(tx);
            return tx;
        }),
    });

    beforeEach(() => {
        jest.useFakeTimers();
        jest.spyOn(console, 'warn').mockImplementation(() => undefined);
        originalDb = db.db;
        originalLocks = Object.getOwnPropertyDescriptor(navigator, 'locks');
        txs = [];
        db.db = fakeDb() as any;
        Object.defineProperty(navigator, 'locks', { configurable: true, value: fakeLocks() });
    });

    afterEach(() => {
        db.db = originalDb;
        if (originalLocks) Object.defineProperty(navigator, 'locks', originalLocks);
        else delete (navigator as any).locks;
        jest.restoreAllMocks();
        jest.useRealTimers();
    });

    it('a small write that never settles frees the lock for the write queued behind it', async () => {
        const first = jest.fn();
        db.saveConversation(conv('a')).catch(first);
        const second = db.saveConversation(conv('b'));
        await flush();
        expect(txs).toHaveLength(1);                    // control: b is queued behind a
        jest.advanceTimersByTime(119_000);
        await flush();
        expect(first).not.toHaveBeenCalled();           // not released early
        expect(txs).toHaveLength(1);
        jest.advanceTimersByTime(1_000);
        await flush();
        expect(first).toHaveBeenCalledTimes(1);
        expect(String(first.mock.calls[0][0])).toMatch(/did not finish in 120000ms/);
        expect(txs).toHaveLength(2);                    // b was not dropped: it runs now
        txs[1].oncomplete();
        await expect(second).resolves.toBeUndefined();
    });

    it('a bulk save is not cut off', async () => {
        const slow = jest.spyOn(db as any, '_saveConversationsWithLock')
            .mockImplementation(() => new Promise(() => undefined));
        const failed = jest.fn();
        db.saveConversations(Array.from({ length: 11 }, (_, i) => conv(`c${i}`))).catch(failed);
        await flush();
        expect(slow).toHaveBeenCalledTimes(1);          // control: the bulk path ran
        jest.advanceTimersByTime(600_000);
        await flush();
        expect(failed).not.toHaveBeenCalled();
    });

    it('an abort with no error event rejects the write and frees the lock', async () => {
        const failed = jest.fn();
        db.saveConversation(conv('a')).catch(failed);
        await flush();
        txs[0].onabort();
        await flush();
        expect(failed).toHaveBeenCalledTimes(1);
        const next = db.saveConversation(conv('b'));
        await flush();
        expect(txs).toHaveLength(2);
        txs[1].oncomplete();
        await expect(next).resolves.toBeUndefined();
    });

    it('repairDatabase saves without re-requesting the lock it holds', async () => {
        const fake = fakeDb();
        jest.spyOn(db, 'init').mockImplementation(async () => { db.db = fake as any; });
        jest.spyOn(db, 'getConversations').mockResolvedValue([conv('ok'), conv('bad')]);
        jest.spyOn(db as any, 'validateConversations')
            .mockImplementation((c: any) => c[0].id !== 'bad');
        const save = jest.spyOn(db as any, '_saveConversationsWithLock').mockResolvedValue(undefined);
        const outer = jest.spyOn(db, 'saveConversations');
        const done = jest.fn();
        void db.repairDatabase().then(done);
        await flush();
        expect(done).toHaveBeenCalledTimes(1);
        expect(save).toHaveBeenCalledWith([expect.objectContaining({ id: 'ok' })]);
        expect(outer).not.toHaveBeenCalled();
    });
});

describe('the cache write gates neither the server push nor a new conversation', () => {
    const CHAT = fs.readFileSync(
        path.join(__dirname, '../../context/ChatContext.tsx'), 'utf8');
    const slice = (start: string, end: string): string => {
        const s = CHAT.indexOf(start);
        expect(s).toBeGreaterThan(-1);
        const e = CHAT.indexOf(end, s + start.length);
        expect(e).toBeGreaterThan(s);
        return CHAT.slice(s, e);
    };

    it('schedules the server push before awaiting IndexedDB', () => {
        const fast = slice('FAST PATH: bypass saveQueue entirely',
            'saveQueue.current = saveQueue.current.then');
        const push = fast.indexOf('pendingDirtyIdsRef.current.add(id)');
        const write = fast.indexOf('await db.saveConversations(nonShells)');
        const broadcast = fast.indexOf("projectSync.post('conversations-changed'");
        expect(push).toBeGreaterThan(-1);
        expect(write).toBeGreaterThan(push);
        expect(broadcast).toBeGreaterThan(write);
    });

    it('shows a new conversation before persisting it', () => {
        const body = slice('const startNewChat = useCallback(',
            'const startNewEphemeralChat = useCallback(');
        const shown = body.indexOf('setCurrentConversationId(newId)');
        const saved = body.indexOf('queueSave([...updatedConversations, newConversation]');
        expect(shown).toBeGreaterThan(-1);
        expect(saved).toBeGreaterThan(shown);
        expect(body).not.toMatch(/await queueSave\(\[\.\.\.updatedConversations/);
    });
});
