/** @jest-environment jsdom */
import React from 'react';
import { act, render, screen, waitFor } from '@testing-library/react';
import {
    __resetForTests, renderClaimCitations, useClaimCitations,
} from '../claimCitations';

let mockRoot = '/project-a';
jest.mock('../../context/ProjectContext', () => ({
    useProjectOptional: () => ({ currentProject: mockRoot ? { path: mockRoot } : null }),
}));

const TEXT = 'Value {{claim:audit.value}}';
const response = (text: string) => ({ ok: true, json: async () => ({ text }) });
const originalFetch = global.fetch;

function Reply({ enabled = true, text = TEXT }: { enabled?: boolean; text?: string }) {
    return <div data-testid="reply">{useClaimCitations(text, enabled)}</div>;
}

beforeEach(() => {
    __resetForTests();
    mockRoot = '/project-a';
});
afterEach(() => {
    global.fetch = originalFetch;
    jest.restoreAllMocks();
});

it('waits until enabled, then displays resolved text without changing the input', async () => {
    const fetchFn = jest.fn().mockResolvedValue(response('Value 12'));
    global.fetch = fetchFn;
    const view = render(<Reply enabled={false} />);
    expect(screen.getByTestId('reply').textContent).toBe(TEXT);
    expect(fetchFn).not.toHaveBeenCalled();
    view.rerender(<Reply />);
    await waitFor(() => expect(screen.getByTestId('reply').textContent).toBe('Value 12'));
    expect(JSON.parse(fetchFn.mock.calls[0][1].body)).toEqual({ text: TEXT });
    view.rerender(<Reply enabled={false} />);
    expect(screen.getByTestId('reply').textContent).toBe(TEXT);
    expect(fetchFn).toHaveBeenCalledTimes(1);
});

it('never displays an old project response after switching projects', async () => {
    let finishA!: (value: any) => void;
    const fetchFn = jest.fn()
        .mockImplementationOnce(() => new Promise(resolve => { finishA = resolve; }))
        .mockResolvedValueOnce(response('Project B value'));
    global.fetch = fetchFn;
    const view = render(<Reply />);
    await waitFor(() => expect(fetchFn).toHaveBeenCalledTimes(1));
    mockRoot = '/project-b';
    view.rerender(<Reply />);
    expect(screen.getByTestId('reply').textContent).toBe(TEXT);
    await waitFor(() => expect(screen.getByTestId('reply').textContent).toBe('Project B value'));
    await act(async () => { finishA(response('Project A value')); });
    expect(screen.getByTestId('reply').textContent).toBe('Project B value');
    expect(fetchFn.mock.calls.map(call => call[1].headers['X-Project-Root']))
        .toEqual(['/project-a', '/project-b']);
});

it('does not use a stale window root when the project provider is empty', () => {
    mockRoot = '';
    (window as any).__ZIYA_CURRENT_PROJECT_PATH__ = '/stale';
    global.fetch = jest.fn();
    render(<Reply />);
    expect(screen.getByTestId('reply').textContent).toBe(TEXT);
    expect(global.fetch).not.toHaveBeenCalled();
});

it('refreshes an expired result on focus', async () => {
    let now = 1000;
    jest.spyOn(Date, 'now').mockImplementation(() => now);
    const fetchFn = jest.fn()
        .mockResolvedValueOnce(response('Value 12'))
        .mockResolvedValueOnce(response('Value 34'));
    global.fetch = fetchFn;
    render(<Reply />);
    await waitFor(() => expect(screen.getByTestId('reply').textContent).toBe('Value 12'));
    now += 60_001;
    act(() => { window.dispatchEvent(new Event('focus')); });
    await waitFor(() => expect(screen.getByTestId('reply').textContent).toBe('Value 34'));
    expect(fetchFn).toHaveBeenCalledTimes(2);
});

it('bounds cached results and never shares them across roots', async () => {
    const fetchFn = jest.fn().mockResolvedValue(response('resolved'));
    await renderClaimCitations(TEXT, fetchFn, '/a');
    await renderClaimCitations(TEXT, fetchFn, '/b');
    expect(fetchFn).toHaveBeenCalledTimes(2);
    for (let i = 0; i < 100; i++) {
        await renderClaimCitations(`${TEXT} ${i}`, fetchFn, '/a');
    }
    await renderClaimCitations(TEXT, fetchFn, '/a');
    expect(fetchFn).toHaveBeenCalledTimes(103);
});
