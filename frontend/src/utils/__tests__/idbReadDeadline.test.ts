import * as fs from 'fs';
import * as path from 'path';
import { db } from '../db';
import { recoverShellMessages } from '../shellRecovery';

jest.mock('uuid', () => ({ v4: () => 'test-id' }));
jest.mock('antd', () => ({ message: {} }));
jest.mock('../emergencyRecovery', () => ({ performEmergencyRecovery: jest.fn() }));

const full = {
    id: 'stalled',
    messages: [
        { role: 'human', content: 'original question' },
        { role: 'assistant', content: 'original answer' },
        { role: 'human', content: 'follow-up' },
    ],
};
const flush = async () => {
    for (let i = 0; i < 10; i++) await Promise.resolve();
};

describe('single-record cache reads cannot strand shell recovery', () => {
    let originalDb: typeof db.db;
    let originalLocks: PropertyDescriptor | undefined;
    let requests: Map<string, any>;
    let transactions: any[];

    beforeEach(() => {
        jest.useFakeTimers();
        jest.spyOn(console, 'warn').mockImplementation(() => undefined);
        originalDb = db.db;
        originalLocks = Object.getOwnPropertyDescriptor(navigator, 'locks');
        requests = new Map();
        transactions = [];
        db.db = {
            objectStoreNames: { contains: () => true },
            transaction: jest.fn(() => {
                const tx = {
                    abort: jest.fn(),
                    objectStore: () => ({
                        get: jest.fn((id: string) => {
                            const request = {};
                            requests.set(id, request);
                            return request;
                        }),
                    }),
                };
                transactions.push(tx);
                return tx;
            }),
        } as any;
        Object.defineProperty(navigator, 'locks', {
            configurable: true, value: undefined,
        });
    });

    afterEach(() => {
        db.db = originalDb;
        if (originalLocks) Object.defineProperty(navigator, 'locks', originalLocks);
        else delete (navigator as any).locks;
        jest.restoreAllMocks();
        jest.useRealTimers();
    });

    it('recovers from the server while another conversation reads normally', async () => {
        const server = jest.fn(async () => full);
        const recovered = jest.fn();
        void recoverShellMessages('stalled', 'project', 2, {
            getIdbRecord: id => db.getConversation(id),
            getServerChat: server,
        }).then(recovered);
        const other = db.getConversation('working');
        requests.get('working').result = { ...full, id: 'working' };
        requests.get('working').onsuccess();
        await expect(other).resolves.toMatchObject({ id: 'working' });
        expect(server).not.toHaveBeenCalled();
        jest.advanceTimersByTime(8_000);
        await flush();
        expect(server).toHaveBeenCalledWith('project', 'stalled');
        expect(recovered).toHaveBeenCalledWith({
            action: 'adopt', source: 'server', messages: full.messages,
        });
        expect(transactions[0].abort).toHaveBeenCalledTimes(1);
        expect(transactions[1].abort).not.toHaveBeenCalled();
        requests.get('stalled').result = { ...full, messages: [] };
        requests.get('stalled').onsuccess();
        await flush();
        expect(recovered).toHaveBeenCalledTimes(1);
    });

    it('cancels a pending lock request without starting a late read', async () => {
        let grant: () => Promise<void>;
        let signal: AbortSignal;
        Object.defineProperty(navigator, 'locks', {
            configurable: true,
            value: { request: jest.fn((_name, options, callback) => {
                signal = options.signal;
                grant = callback;
                return new Promise(() => {});
            }) },
        });
        const done = jest.fn();
        void db.getConversation('stalled').then(done);
        jest.advanceTimersByTime(8_000);
        await flush();
        expect(done).toHaveBeenCalledWith(null);
        expect(signal!.aborted).toBe(true);
        await grant!();
        expect(db.db!.transaction).not.toHaveBeenCalled();
    });

    it('bounds initialization and does not read after it eventually finishes', async () => {
        db.db = null;
        let initialized: () => void;
        const init = jest.spyOn(db, 'init').mockImplementation(() =>
            new Promise<void>(resolve => { initialized = resolve; }));
        const done = jest.fn();
        void db.getConversation('stalled').then(done);
        expect(init).toHaveBeenCalledTimes(1);
        jest.advanceTimersByTime(8_000);
        await flush();
        expect(done).toHaveBeenCalledWith(null);
        initialized!();
        await flush();
        expect(done).toHaveBeenCalledTimes(1);
    });
});

test('shell appends persist the queue before starting recovery', () => {
    const source = fs.readFileSync(
        path.join(__dirname, '../../context/ChatContext.tsx'), 'utf8');
    const start = source.indexOf('const pending = queue.get(conversationId)');
    expect(start).toBeGreaterThan(-1);
    const save = source.indexOf('saveHeldMessages(conversationId, queue.get(conversationId)!)', start);
    const recover = source.indexOf('recoverShellMessages(conversationId, pid', start);
    expect(save).toBeGreaterThan(start);
    expect(recover).toBeGreaterThan(save);
});
