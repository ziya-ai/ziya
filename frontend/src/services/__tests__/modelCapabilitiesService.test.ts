/**
 * @jest-environment jsdom
 *
 * One capabilities request, however many components ask.
 *
 * EditSection (one per human message) used to call invalidateCache() and
 * then getCapabilities() when it mounted and again on every 'modelChanged'
 * event.  Invalidating drops the shared request, so each instance sent its
 * own: opening a 216-message conversation issued 109 GET
 * /api/model-capabilities requests (stall hunt, 2026-12-04), which held the
 * browser's six connections ahead of the conversation's own load.
 */
import * as fs from 'fs';
import * as path from 'path';

const load = () => {
    let mod: any;
    jest.isolateModules(() => { mod = require('../modelCapabilitiesService'); });
    return mod.modelCapabilitiesService;
};
const answer = (body: unknown) => ({ ok: true, status: 200, json: async () => body });

describe('modelCapabilitiesService', () => {
    let fetchMock: jest.Mock;
    beforeEach(() => {
        fetchMock = jest.fn(async () => answer({ supports_vision: true }));
        (global as any).fetch = fetchMock;
    });

    it('sends one request for many simultaneous callers', async () => {
        const service = load();
        const results = await Promise.all(Array.from({ length: 109 }, () => service.getCapabilities()));
        expect(results.every((r: any) => r.supports_vision === true)).toBe(true);
        expect(fetchMock).toHaveBeenCalledTimes(1);
        await service.getCapabilities();                       // cached afterwards
        expect(fetchMock).toHaveBeenCalledTimes(1);
    });

    it('asks again once per model change, not once per listener', async () => {
        const service = load();
        const seen: boolean[] = [];
        // What each EditSection does: re-check when the model changes.
        const listeners = Array.from({ length: 40 }, () => () => {
            service.getCapabilities().then((c: any) => seen.push(!!c.supports_vision));
        });
        listeners.forEach(l => window.addEventListener('modelChanged', l));
        try {
            await service.getCapabilities();
            expect(fetchMock).toHaveBeenCalledTimes(1);
            fetchMock.mockImplementation(async () => answer({ supports_vision: false }));
            window.dispatchEvent(new CustomEvent('modelChanged'));
            await new Promise(r => setTimeout(r, 0));
            expect(fetchMock).toHaveBeenCalledTimes(2);        // one more, shared by all 40
            expect(seen).toHaveLength(40);
            expect(seen.every(v => v === false)).toBe(true);   // and it is the new model's answer
        } finally {
            listeners.forEach(l => window.removeEventListener('modelChanged', l));
        }
    });

    it('does not keep a failed request as the answer', async () => {
        const service = load();
        fetchMock.mockImplementationOnce(async () => { throw new Error('offline'); });
        await expect(service.getCapabilities()).rejects.toThrow('offline');
        await expect(service.getCapabilities()).resolves.toEqual({ supports_vision: true });
        expect(fetchMock).toHaveBeenCalledTimes(2);
    });

    it('EditSection asks without invalidating', () => {
        const src = fs.readFileSync(path.join(__dirname, '..', '..', 'components', 'EditSection.tsx'), 'utf8');
        expect(src).toContain('modelCapabilitiesService.getCapabilities()');
        expect(src).not.toMatch(/modelCapabilitiesService\.invalidateCache\(/);
    });
});
