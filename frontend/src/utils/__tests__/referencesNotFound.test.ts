/**
 * A conversation with no record yet answers 404 on its references read.
 * Reported 2026-12-08: the hook logged that as "references fetch failed".
 */
import * as fs from 'fs';
import * as path from 'path';
import { fetchReferences } from '../../apis/referencesApi';

const answer = (status: number, body: unknown = {}) =>
    ({ ok: status >= 200 && status < 300, status, json: async () => body }) as Response;

describe('references read', () => {
    const realFetch = global.fetch;
    afterEach(() => { global.fetch = realFetch; });

    it('rejects with the status, so a caller can tell "no record" from a failure', async () => {
        global.fetch = jest.fn(async () => answer(404)) as unknown as typeof fetch;
        await expect(fetchReferences('p', 'c')).rejects.toMatchObject({ status: 404 });
        global.fetch = jest.fn(async () => answer(500)) as unknown as typeof fetch;
        await expect(fetchReferences('p', 'c')).rejects.toMatchObject({ status: 500 });
    });

    it('still resolves with the view on 200', async () => {
        const view = { turn: 1, summary: {}, references: [] };
        global.fetch = jest.fn(async () => answer(200, view)) as unknown as typeof fetch;
        await expect(fetchReferences('p', 'c')).resolves.toEqual(view);
    });

    it('the hook warns for every status but 404', () => {
        const hook = fs.readFileSync(
            path.resolve(__dirname, '..', '..', 'hooks', 'useConversationReferences.ts'), 'utf8');
        expect(hook).toContain("?.status !== 404) console.warn('references fetch failed', e)");
    });
});
