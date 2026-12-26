/**
 * @jest-environment jsdom
 *
 * The delegate-status poll survives a request that is never answered.
 *
 * The poll runs one cycle at a time behind an in-flight flag.  Measured on
 * the 2026-12-04 stall hunt: 10 requests per 30 s normally, 1 in 60 s while
 * one stayed unanswered, because the flag was never cleared.
 */
import { renderHook, act } from '@testing-library/react';

jest.mock('../../utils/projectSync', () => ({ projectSync: { post: jest.fn() } }));
jest.mock('../../api/conversationSyncApi', () => ({ getChat: jest.fn(async () => null) }));

import { useDelegatePolling } from '../useDelegatePolling';
import { SINGLE_TIMEOUT_MS, _muteDiagnosisForTests } from '../../api/timedFetch';

const folders: any[] = [{ id: 'f1', name: 'plan', taskPlan: { status: 'running', delegate_specs: [] } }];

describe('useDelegatePolling', () => {
    let sent: number;
    let answerLater: boolean;
    beforeEach(() => {
        // The timeout diagnosis sends two probes through the same fetch; `sent`
        // counts the poll's requests.
        _muteDiagnosisForTests();
        jest.useFakeTimers();
        sent = 0; answerLater = false;
        (global as any).fetch = jest.fn((_url: string, init?: RequestInit) => {
            sent += 1;
            if (sent > 1 && answerLater) {
                return Promise.resolve({ ok: true, status: 200, json: async () => ({
                    plan_id: 'p1', name: 'plan', status: 'completed', delegates: {} }) });
            }
            return new Promise((_resolve, reject) => {
                init?.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
            });
        });
    });
    afterEach(() => { jest.clearAllTimers(); jest.useRealTimers(); });

    it('polls again after an unanswered request, and applies the next answer', async () => {
        const setConversations = jest.fn();
        const setFolders = jest.fn();
        const { unmount } = renderHook(() => useDelegatePolling('proj', folders, setConversations, setFolders));
        await act(async () => { await Promise.resolve(); });
        expect(sent).toBe(1);
        // Ticks every 3 s find the cycle still in flight.
        await act(async () => { jest.advanceTimersByTime(SINGLE_TIMEOUT_MS - 1000); });
        expect(sent).toBe(1);
        answerLater = true;
        await act(async () => { jest.advanceTimersByTime(1500); });   // the deadline passes
        await act(async () => { jest.advanceTimersByTime(3000); });   // the next tick
        expect(sent).toBe(2);
        expect(setFolders).toHaveBeenCalled();                        // the plan's completion landed
        unmount();
    });
});
