/**
 * Automatically added context files: what the Files panel's "Remove N
 * auto-added" button counts and clears.
 *
 * The defect (2026-11-20): a file the conversation wrote is added to its
 * context by the server (app/utils/auto_context.py) and announced to the tab
 * with 'syncContextFromBackend'.  The tab checked the file but did not record
 * it as auto-added, so the button, which reads only the tab's own list,
 * never offered to remove it; and unchecking it by hand left it on the chat
 * record, from which every prompt is still built.
 */
import {
    allContextFiles,
    autoAddedSummary,
    backendAutoAdded,
    clearAutoContext,
    fetchAutoContext,
    userSelectedKeys,
} from '../autoAddedContext';

describe('userSelectedKeys: what "Remove all files" is offered for', () => {
    it('is the checked keys that are not auto-added', () => {
        expect(userSelectedKeys(['a.py', 'src', 'auto.py'], ['auto.py'])).toEqual(['a.py', 'src']);
    });

    it('is empty when everything checked is auto-added, so the button hides', () => {
        // Control: the same selection with one file not auto-added is not empty.
        expect(userSelectedKeys(['auto.py', 'b.py'], ['auto.py'])).toEqual(['b.py']);
        expect(userSelectedKeys(['auto.py'], ['auto.py', 'other.py'])).toEqual([]);
        expect(userSelectedKeys([], [])).toEqual([]);
    });

    it('compares keys as strings and drops empty ones', () => {
        expect(userSelectedKeys([1, '', 'x'], ['1'])).toEqual(['x']);
    });
});

describe('allContextFiles: the count on "Remove all N files"', () => {
    it('is the checked files plus the auto-added ones, each once', () => {
        // auto.py is checked and auto-added; server.py only the record holds.
        expect(allContextFiles(['a.py', 'auto.py'], ['auto.py', 'server.py']))
            .toEqual(['a.py', 'auto.py', 'server.py']);
    });

    it('is the selection alone when nothing is auto-added', () => {
        expect(allContextFiles(['a.py', 'b.py'], [])).toEqual(['a.py', 'b.py']);
        expect(allContextFiles([], [])).toEqual([]);
    });
});

describe('backendAutoAdded', () => {
    it('records files the backend added that were not already checked', () => {
        expect(backendAutoAdded(['a.py', 'b.py'], ['b.py', 'c.py'], 'auto_context_write')).toEqual(['a.py']);
        expect(backendAutoAdded(['a.py'], [], 'diff_validation')).toEqual(['a.py']);
        expect(backendAutoAdded(['a.py'], [], undefined)).toEqual(['a.py']);
    });

    it('never claims a file the user had already checked', () => {
        expect(backendAutoAdded(['a.py'], ['a.py'], 'auto_context_write')).toEqual([]);
    });

    it('leaves files the model asked for with context_add_file alone', () => {
        // Control: the same input under another reason is recorded.
        expect(backendAutoAdded(['a.py'], [], 'auto_context_write')).toEqual(['a.py']);
        expect(backendAutoAdded(['a.py'], [], 'model_context_management')).toEqual([]);
    });

    it('does not repeat a path', () => {
        expect(backendAutoAdded(['a.py', 'a.py'], [], 'x')).toEqual(['a.py']);
    });
});

describe('autoAddedSummary', () => {
    const tabTokens = (p: string) => ({ 'tab.py': 100, 'both.py': 40 } as Record<string, number>)[p] ?? 0;

    it('is the union of the tab list and the conversation record', () => {
        const s = autoAddedSummary(
            new Set(['tab.py', 'both.py']),
            [{ path: 'both.py', tokens: 55 }, { path: 'server.py', tokens: 300 }],
            tabTokens,
        );
        expect(s.paths).toEqual(['tab.py', 'both.py', 'server.py']);
        // A file in both is counted once, at the tab's figure when it has one.
        expect(s.tokens).toBe(100 + 40 + 300);
    });

    it('counts a server-only file: the case the button used to miss', () => {
        const s = autoAddedSummary(new Set(), [{ path: 'server.py', tokens: 300 }], tabTokens);
        expect(s.paths).toEqual(['server.py']);
        expect(s.tokens).toBe(300);
    });

    it('falls back to the server figure when the tab has none', () => {
        const s = autoAddedSummary(new Set(['x.py']), [{ path: 'x.py', tokens: 70 }], () => 0);
        expect(s.tokens).toBe(70);
    });

    it('is empty when both are', () => {
        expect(autoAddedSummary(new Set(), [], tabTokens)).toEqual({ paths: [], tokens: 0 });
    });
});

describe('API', () => {
    const calls: Array<{ url: string; method: string }> = [];
    let answer: { ok: boolean; status: number; body: any };

    beforeEach(() => {
        calls.length = 0;
        answer = { ok: true, status: 200, body: {} };
        (global as any).fetch = jest.fn(async (url: string, init: any = {}) => {
            calls.push({ url, method: init.method || 'GET' });
            return { ok: answer.ok, status: answer.status, json: async () => answer.body };
        });
    });

    it('fetches the conversation\'s list', async () => {
        answer.body = { files: [{ path: 'a.py', tokens: 5 }], tokens: 5 };
        const view = await fetchAutoContext('p 1', 'c/1');
        expect(view.files).toEqual([{ path: 'a.py', tokens: 5 }]);
        expect(calls).toEqual([{ url: '/api/v1/projects/p%201/chats/c%2F1/auto-context', method: 'GET' }]);
    });

    it('a failed or malformed list is empty, not an error', async () => {
        answer = { ok: false, status: 404, body: {} };
        expect(await fetchAutoContext('p', 'c')).toEqual({ files: [], tokens: 0 });
        answer = { ok: true, status: 200, body: { files: 'no' } };
        expect(await fetchAutoContext('p', 'c')).toEqual({ files: [], tokens: 0 });
        (global as any).fetch = jest.fn(async () => { throw new TypeError('network'); });
        expect(await fetchAutoContext('p', 'c')).toEqual({ files: [], tokens: 0 });
    });

    it('clears with DELETE on the same path', async () => {
        answer.body = { removed: ['a.py'], tokens: 5 };
        expect(await clearAutoContext('p', 'c')).toEqual({ removed: ['a.py'], tokens: 5 });
        expect(calls).toEqual([{ url: '/api/v1/projects/p/chats/c/auto-context', method: 'DELETE' }]);
    });

    it('a failed clear rejects, so the button can say so', async () => {
        answer = { ok: false, status: 500, body: {} };
        await expect(clearAutoContext('p', 'c')).rejects.toThrow('500');
    });
});
