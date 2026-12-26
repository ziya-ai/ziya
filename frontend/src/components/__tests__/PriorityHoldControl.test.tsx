/** @jest-environment jsdom */
import React from 'react';
import { act, fireEvent, render, screen } from '@testing-library/react';
import '@testing-library/jest-dom';
import PriorityHoldControl, { parsePriority } from '../PriorityHoldControl';

// Hold other work / Release under the composer (app/utils/priority_hold.py).
// Asserted on what the control shows and on the requests it sends.  The
// requests go to the page's own origin: turn streams are on a WebSocket
// (utils/chatTurnMux.ts), so they no longer hold the HTTP connections a
// claim would have waited behind, and there is no second "lane" origin.

const status = (over: Record<string, unknown> = {}) => ({
    conversation: 'c1', active: false, owner: null, label: '', mine: false, held: false,
    waiting: [], others: 0, idleReleaseSeconds: 900, ...over,
});
const reply = (body: unknown, ok = true) => ({ ok, json: async () => body });
const flush = async () => {
    await act(async () => { for (let i = 0; i < 8; i += 1) await Promise.resolve(); });
};
const posts = () => (fetch as jest.Mock).mock.calls
    .filter(c => c[1]?.method === 'POST').map(c => c[0]);

beforeEach(() => {
    jest.useFakeTimers();
    (global as any).fetch = jest.fn().mockResolvedValue(reply(status()));
});
afterEach(() => {
    jest.useRealTimers();
    delete (global as any).fetch;
});

test('renders nothing when there is no hold and no other work', async () => {
    const view = render(<PriorityHoldControl conversationId="c1" />);
    await flush();
    expect((fetch as jest.Mock).mock.calls[0][0]).toBe('/api/v1/priority?conversation=c1');
    expect(view.container).toBeEmptyDOMElement();
});

test('offers to hold other work when other work is running, and claims', async () => {
    (fetch as jest.Mock).mockResolvedValue(reply(status({ others: 3 })));
    render(<PriorityHoldControl conversationId="c1" />);
    await flush();
    expect(screen.getByTestId('priority-hold')).toHaveTextContent('3 other turns or runs are working');
    (fetch as jest.Mock).mockResolvedValue(reply(status({
        active: true, owner: 'c1', mine: true, waiting: ['a', 'b'], others: 3 })));
    fireEvent.click(screen.getByRole('button', { name: 'Hold other work' }));
    await flush();
    expect(posts()).toEqual(['/api/v1/chats/c1/priority/claim']);
    expect(screen.getByRole('status')).toHaveTextContent(
        'Other work is held while you work here · 2 waiting');
    expect(screen.queryByRole('button', { name: 'Hold other work' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Take priority' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Release' })).toBeInTheDocument();
});

test('the owner sees how much other work is still finishing before it waits', async () => {
    (fetch as jest.Mock).mockResolvedValue(reply(status({
        active: true, owner: 'c1', owners: ['c1'], mine: true, waiting: ['a', 'b'], running: 3 })));
    render(<PriorityHoldControl conversationId="c1" />);
    await flush();
    expect(screen.getByRole('status')).toHaveTextContent(
        'Other work is held while you work here · 2 waiting · 3 still finishing');
    (fetch as jest.Mock).mockResolvedValue(reply(status({
        active: true, owner: 'c1', owners: ['c1'], mine: true, waiting: ['a', 'b', 'c'], running: 0 })));
    await act(async () => { jest.advanceTimersByTime(5000); });
    await flush();
    expect(screen.getByRole('status')).toHaveTextContent('3 waiting · nothing else is running');
    expect(screen.getByRole('status')).not.toHaveTextContent('still finishing');
});

test('parsePriority reads running and ignores a malformed one', () => {
    expect(parsePriority(status({ active: true, running: 4 }), 'c1')?.running).toBe(4);
    expect(parsePriority(status({ active: true, running: 'x' }), 'c1')?.running).toBe(0);
    expect(parsePriority(status({ active: true }), 'c1')?.running).toBe(0);
});

test('a conversation held by another one says who has priority and can release or take it', async () => {
    (fetch as jest.Mock).mockResolvedValue(reply(status({
        active: true, owner: 'c9', label: 'Outage', held: true, waiting: ['c1'] })));
    render(<PriorityHoldControl conversationId="c1" />);
    await flush();
    expect(screen.getByRole('status')).toHaveTextContent(
        '“Outage” has priority · this conversation waits at its next model call');
    expect(screen.getByRole('button', { name: 'Take priority' })).toBeInTheDocument();
    (fetch as jest.Mock).mockResolvedValue(reply(status()));
    fireEvent.click(screen.getByRole('button', { name: 'Release' }));
    await flush();
    expect(posts()).toEqual(['/api/v1/chats/c1/priority/release']);
    expect(screen.queryByTestId('priority-hold')).toBeNull();
});

test('a held conversation can share priority instead of taking or releasing it', async () => {
    (fetch as jest.Mock).mockResolvedValue(reply(status({
        active: true, owner: 'c9', owners: ['c9'], label: 'Outage', held: true, waiting: ['c1'] })));
    render(<PriorityHoldControl conversationId="c1" />);
    await flush();
    expect(screen.getByRole('button', { name: 'Take priority' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Release' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Stop sharing' })).toBeNull();
    (fetch as jest.Mock).mockResolvedValue(reply(status({
        active: true, owner: 'c9', owners: ['c9', 'c1'], label: 'Outage', mine: true })));
    fireEvent.click(screen.getByRole('button', { name: 'Share priority' }));
    await flush();
    expect(posts()).toEqual(['/api/v1/chats/c1/priority/share']);
    expect(screen.getByRole('status')).toHaveTextContent(
        'Other work is held while you work here · shared with 1 other conversation');
    expect(screen.queryByRole('button', { name: 'Share priority' })).toBeNull();
    (fetch as jest.Mock).mockResolvedValue(reply(status({
        active: true, owner: 'c9', owners: ['c9'], label: 'Outage', held: true })));
    fireEvent.click(screen.getByRole('button', { name: 'Stop sharing' }));
    await flush();
    expect(posts()).toEqual(['/api/v1/chats/c1/priority/share', '/api/v1/chats/c1/priority/leave']);
    expect(screen.getByRole('button', { name: 'Share priority' })).toBeInTheDocument();
});

test('a shared hold names how many conversations have it, and its own work is not offered a share', async () => {
    (fetch as jest.Mock).mockResolvedValue(reply(status({
        active: true, owner: 'c9', owners: ['c9', 'c8', 'c7'], label: 'Outage', held: true })));
    const view = render(<PriorityHoldControl conversationId="c1" />);
    await flush();
    expect(screen.getByRole('status')).toHaveTextContent(
        '“Outage” and 2 others have priority · this conversation waits at its next model call');
    view.unmount();
    (fetch as jest.Mock).mockResolvedValue(reply(status({ active: true, owner: 'c9', owners: ['c9'] })));
    render(<PriorityHoldControl conversationId="c1" />);
    await flush();
    expect(screen.queryByRole('button', { name: 'Share priority' })).toBeNull();
});

test('work of the conversation that has priority is told it is not held', async () => {
    (fetch as jest.Mock).mockResolvedValue(reply(status({ active: true, owner: 'c9' })));
    render(<PriorityHoldControl conversationId="c1" />);
    await flush();
    expect(screen.getByRole('status')).toHaveTextContent(
        'Another conversation has priority · this conversation is part of its work');
});

test('a failed claim says so and keeps the control', async () => {
    (fetch as jest.Mock).mockResolvedValue(reply(status({ others: 1 })));
    render(<PriorityHoldControl conversationId="c1" />);
    await flush();
    (fetch as jest.Mock).mockImplementation((_url: string, init?: any) =>
        Promise.resolve(init?.method === 'POST' ? reply({}, false) : reply(status({ others: 1 }))));
    fireEvent.click(screen.getByRole('button', { name: 'Hold other work' }));
    await flush();
    expect(screen.getByRole('alert')).toHaveTextContent('Could not hold other work.');
    expect(screen.getByRole('button', { name: 'Hold other work' })).toBeInTheDocument();
});

test('polls, and a failed poll hides a stale hold', async () => {
    (fetch as jest.Mock).mockResolvedValue(reply(status({ active: true, owner: 'c1', mine: true })));
    render(<PriorityHoldControl conversationId="c1" />);
    await flush();
    expect(screen.getByRole('status')).toBeInTheDocument();
    (fetch as jest.Mock).mockRejectedValue(new Error('offline'));
    await act(async () => { jest.advanceTimersByTime(5000); });
    await flush();
    expect(screen.queryByTestId('priority-hold')).toBeNull();
});

test('an answer for another conversation is not shown', () => {
    expect(parsePriority(status({ conversation: 'other', active: true }), 'c1')).toBeNull();
    expect(parsePriority(null, 'c1')).toBeNull();
    expect(parsePriority(status({ active: true, mine: true, waiting: ['a'] }), 'c1')).toEqual({
        active: true, label: '', mine: true, held: false, holders: 1, waiting: 1, running: 0, others: 0 });
    expect(parsePriority(status({ active: true, owners: ['c9', 'c1'], mine: true }), 'c1')?.holders).toBe(2);
});

test('the composer mounts it and a held turn says why it is waiting', () => {
    // The hops from the control and the server's state to what is on screen.
    // eslint-disable-next-line @typescript-eslint/no-var-requires
    const fs = require('fs'), path = require('path');
    const read = (...p: string[]) => fs.readFileSync(path.join(__dirname, '..', ...p), 'utf8');
    const composer: string = read('SendChatContainer.tsx');
    expect(composer).toContain("import PriorityHoldControl from './PriorityHoldControl'");
    expect(composer).toContain('<PriorityHoldControl conversationId={currentConversationId} />');
    const indicator: string = read('StreamedContent.tsx');
    expect(indicator).toMatch(/processingState === 'held_for_priority' \? '[^']*another conversation has priority/);
    const active = indicator.slice(indicator.indexOf('const ACTIVE_STATES'), indicator.indexOf('];', indicator.indexOf('const ACTIVE_STATES')));
    expect(active).toContain("'held_for_priority'");
});
