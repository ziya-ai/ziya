/**
 * An aborted transaction settles the call that opened it.
 *
 * A transaction that aborts with no request error (the quota is exceeded at
 * commit, the connection is force-closed) fires `abort` and nothing else.
 * importConversations, deleteConversation and the bulk-format migration
 * listened for `complete` and `error` only.  Measured on the 2026-12-04
 * stall hunt with a real QuotaExceededError: importConversations stayed
 * pending with the cross-tab `ziya-db-write` lock held, and a later small
 * save waited behind it.  The lock is shared by every tab on the origin, so
 * no tab could save to IndexedDB until the importing tab was reloaded.
 */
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
        isHeld: () => held,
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

describe('an aborted transaction settles its caller', () => {
    let originalDb: typeof db.db;
    let originalLocks: PropertyDescriptor | undefined;
    let locks: ReturnType<typeof fakeLocks>;
    let txs: any[];
    const fakeDb = () => ({
        objectStoreNames: { contains: () => true },
        close: jest.fn(),
        transaction: jest.fn(() => {
            const tx: any = {
                error: null,
                objectStore: () => ({ get: () => ({}), put: jest.fn(), delete: jest.fn() }),
            };
            txs.push(tx);
            return tx;
        }),
    });

    beforeEach(() => {
        for (const m of ['log', 'warn', 'error'] as const) {
            jest.spyOn(console, m).mockImplementation(() => undefined);
        }
        originalDb = db.db;
        originalLocks = Object.getOwnPropertyDescriptor(navigator, 'locks');
        txs = [];
        locks = fakeLocks();
        db.db = fakeDb() as any;
        Object.defineProperty(navigator, 'locks', { configurable: true, value: locks });
        jest.spyOn(db, 'getConversations').mockResolvedValue([]);
    });

    afterEach(() => {
        db.db = originalDb;
        if (originalLocks) Object.defineProperty(navigator, 'locks', originalLocks);
        else delete (navigator as any).locks;
        jest.restoreAllMocks();
    });

    it('an aborted import rejects and gives the write lock back', async () => {
        const failed = jest.fn();
        db.importConversations(JSON.stringify([conv('a'), conv('b')])).catch(failed);
        await flush();
        expect(txs).toHaveLength(1);                    // the import reached its transaction
        expect(locks.isHeld()).toBe(true);              // ... holding the write lock
        txs[0].error = new DOMException('quota', 'QuotaExceededError');
        txs[0].onabort();                               // the only event a commit-time quota failure fires
        await flush();
        expect(failed).toHaveBeenCalledTimes(1);
        expect(locks.isHeld()).toBe(false);
        // The save that was waiting behind the import in another tab runs now.
        const next = db.saveConversation(conv('c'));
        await flush();
        expect(txs).toHaveLength(2);
        txs[1].oncomplete();
        await expect(next).resolves.toBeUndefined();
    });

    it('a completed import still resolves', async () => {
        const done = db.importConversations(JSON.stringify([conv('a')]));
        await flush();
        expect(txs).toHaveLength(1);
        txs[0].oncomplete();
        await expect(done).resolves.toBeUndefined();
        expect(locks.isHeld()).toBe(false);
    });

    it('an aborted delete rejects', async () => {
        const failed = jest.fn();
        db.deleteConversation('a').catch(failed);
        await flush();
        expect(txs).toHaveLength(1);
        txs[0].onabort();
        await flush();
        expect(failed).toHaveBeenCalledTimes(1);
        expect(String(failed.mock.calls[0][0])).toMatch(/aborted/);
    });

    it('an aborted migration rejects and is not retried', async () => {
        const store = { get: () => ({} as any), put: jest.fn(), delete: jest.fn() };
        (db.db as any).transaction = jest.fn(() => {
            const tx: any = { error: null, objectStore: () => store };
            txs.push(tx);
            return tx;
        });
        (db as any).migrated = false;
        const failed = jest.fn();
        (db as any)._migrateBulkToPerRecord().catch(failed);
        await flush();
        expect(txs).toHaveLength(1);
        txs[0].onabort();
        await flush();
        expect(failed).toHaveBeenCalledTimes(1);
        expect((db as any).migrated).toBe(true);
    });
});
