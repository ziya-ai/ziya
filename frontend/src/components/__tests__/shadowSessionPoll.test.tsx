/**
 * @jest-environment jsdom
 *
 * The attached-shadow poll keeps at most one request pending.
 *
 * useAttachedShadowSessions is mounted in every composer and polls every 5 s.
 * It had no in-flight guard and no deadline, so while the server did not
 * answer, each tick left one more request pending.  Four of them plus a
 * tab's two streams are the browser's six connections per origin: an Apply
 * click then waited in the browser until the server answered (measured on
 * the 2026-12-04 stall hunt: 77 polls reached a blocked handler, Apply
 * waited 8 s; with a guard and a deadline, one connection).
 */
import { renderHook, act } from '@testing-library/react';

jest.mock('antd', () => ({ Tooltip: ({ children }: any) => children }));
jest.mock('@ant-design/icons', () => ({ CodeOutlined: () => null }));
jest.mock('../../context/ThemeContext', () => ({ useTheme: () => ({ isDarkMode: false }) }));
const mockPublish = jest.fn();
jest.mock('../../utils/shadowPresence', () => ({
    publishAttachedShadow: (...a: any[]) => mockPublish(...a),
}));

import { useAttachedShadowSessions } from '../ShadowSessionChip';

describe('useAttachedShadowSessions', () => {
    let pending: number;
    let maxPending: number;
    let sent: number;
    let respond: ((body: unknown) => void) | null;

    beforeEach(() => {
        jest.useFakeTimers();
        pending = 0; maxPending = 0; sent = 0; respond = null;
        mockPublish.mockClear();
        (global as any).fetch = jest.fn((_url: string, init?: RequestInit) => new Promise((resolve, reject) => {
            sent += 1; pending += 1; maxPending = Math.max(maxPending, pending);
            const done = () => { pending -= 1; };
            respond = (body) => { done(); resolve({ ok: true, status: 200, json: async () => body }); };
            init?.signal?.addEventListener('abort', () => { done(); reject(new DOMException('aborted', 'AbortError')); });
        }));
    });
    afterEach(() => { jest.clearAllTimers(); jest.useRealTimers(); });

    it('never has more than one request pending while the server does not answer', async () => {
        const { unmount } = renderHook(() => useAttachedShadowSessions('conv-1'));
        for (let i = 0; i < 12; i++) {
            await act(async () => { jest.advanceTimersByTime(5000); });
        }
        expect(sent).toBeGreaterThan(3);          // it kept polling: each unanswered poll was given up on
        expect(maxPending).toBe(1);
        unmount();
    });

    it('still reports sessions when the server answers', async () => {
        const { result, unmount } = renderHook(() => useAttachedShadowSessions('conv-1'));
        expect(sent).toBe(1);
        await act(async () => { respond!({ sessions: [{ id: 's1', label: 'prod' }] }); });
        expect(result.current.map((s: any) => s.id)).toEqual(['s1']);
        expect(mockPublish).toHaveBeenCalledWith('conv-1', true);
        await act(async () => { jest.advanceTimersByTime(5000); });
        expect(sent).toBe(2);                      // and the next tick polls again
        unmount();
    });
});
