/** @jest-environment jsdom */
import React from 'react';
import { act, fireEvent, render, screen } from '@testing-library/react';
import '@testing-library/jest-dom';
import * as fs from 'fs';
import * as path from 'path';
import * as ts from 'typescript';
import ChildWaitIndicator from '../ChildWaitIndicator';

const reply = (conversationId: string, remaining: number) => ({
    ok: true, json: async () => ({ conversationId, remaining }),
});
const flush = async () => { await act(async () => { await Promise.resolve(); }); };

beforeEach(() => {
    jest.useFakeTimers();
    (global as any).fetch = jest.fn().mockResolvedValue(reply('parent', 3));
});
afterEach(() => {
    jest.useRealTimers();
    delete (global as any).fetch;
});

test('polls the parent, updates the count, and clears when settled', async () => {
    const view = render(<ChildWaitIndicator conversationId="parent" />);
    await flush();
    expect(fetch).toHaveBeenCalledWith('/api/v1/chats/parent/supervisor/wait',
        expect.objectContaining({ signal: expect.anything() }));
    expect(screen.getByRole('status')).toHaveTextContent('Waiting for 3 children · You can keep chatting');
    expect(screen.queryByRole('button')).toBeNull();
    (fetch as jest.Mock).mockResolvedValue(reply('parent', 1));
    await act(async () => { jest.advanceTimersByTime(4000); });
    expect(screen.getByRole('status')).toHaveTextContent('Waiting for 1 child');
    (fetch as jest.Mock).mockResolvedValue(reply('parent', 0));
    fireEvent.focus(window);
    await flush();
    expect(screen.queryByRole('status')).toBeNull();
    view.unmount();
    const calls = (fetch as jest.Mock).mock.calls.length;
    await act(async () => { jest.advanceTimersByTime(8000); });
    expect(fetch).toHaveBeenCalledTimes(calls);
});

test('a late response from the old conversation cannot appear in the new one', async () => {
    let finish!: (value: any) => void;
    (fetch as jest.Mock).mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    const view = render(<ChildWaitIndicator conversationId="parent" />);
    (fetch as jest.Mock).mockResolvedValue(reply('other', 0));
    view.rerender(<ChildWaitIndicator conversationId="other" />);
    await flush();
    await act(async () => { finish(reply('parent', 3)); });
    expect(screen.queryByRole('status')).toBeNull();
    expect(fetch).toHaveBeenCalledWith('/api/v1/chats/other/supervisor/wait',
        expect.anything());
});

test('failed requests hide stale counts and polling recovers', async () => {
    render(<ChildWaitIndicator conversationId="parent" />);
    await flush();
    expect(screen.getByRole('status')).toBeInTheDocument();
    (fetch as jest.Mock).mockRejectedValue(new Error('offline'));
    await act(async () => { jest.advanceTimersByTime(4000); });
    expect(screen.queryByRole('status')).toBeNull();
    (fetch as jest.Mock).mockResolvedValue(reply('parent', 2));
    fireEvent(document, new Event('visibilitychange'));
    await flush();
    expect(screen.getByRole('status')).toHaveTextContent('Waiting for 2 children');
});

test('no conversation makes no request', async () => {
    render(<ChildWaitIndicator conversationId={null} />);
    await flush();
    expect(fetch).not.toHaveBeenCalled();
    expect(screen.queryByRole('status')).toBeNull();
});

test('the real composer mounts the indicator for its current conversation', () => {
    const source = fs.readFileSync(path.join(__dirname, '..', 'SendChatContainer.tsx'), 'utf8');
    const tree = ts.createSourceFile('SendChatContainer.tsx', source,
        ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
    let mounted = false;
    const visit = (node: ts.Node) => {
        if (ts.isJsxSelfClosingElement(node) && node.tagName.getText(tree) === 'ChildWaitIndicator') {
            mounted = node.attributes.properties.some(attribute =>
                ts.isJsxAttribute(attribute) && attribute.name.getText(tree) === 'conversationId'
                && !!attribute.initializer && ts.isJsxExpression(attribute.initializer)
                && attribute.initializer.expression?.getText(tree) === 'currentConversationId');
        }
        ts.forEachChild(node, visit);
    };
    visit(tree);
    expect(mounted).toBe(true);
    const css = fs.readFileSync(path.join(__dirname, '..', 'ChildWaitIndicator.css'), 'utf8');
    expect(css).toMatch(/prefers-reduced-motion:\s*reduce/);
    expect(css).toMatch(/animation:\s*none/);
});

// ── the tree status (2026-12-06) ─────────────────────────────────────────
// Children worked for hours or days and the parent showed only a count, so
// nobody could tell a tree making progress from one that was stuck.

const NOW = Date.parse('2026-12-06T12:00:00Z');
const MIN = 60_000;
const withTree = (remaining: number, tree: any) => ({
    ok: true, json: async () => ({ conversationId: 'parent', remaining, tree }),
});
const node = (id: string, parent: string, depth: number, title: string, state: string, extra: any = {}) =>
    ({ id, parent, depth, title, state, activityAt: null, held: [], waitingOn: [], pokes: 0, reason: '', ...extra });
const TREE = {
    nodes: [
        node('a', 'parent', 1, 'Avenue A', 'waiting', { activityAt: NOW - 3 * 86_400_000 }),
        node('g1', 'a', 2, 'Deep one', 'running',
            { activityAt: NOW - 4 * MIN, held: ['tool:job_wait'], pokes: 2 }),
        node('b', 'parent', 1, 'Avenue B', 'failed', { pokes: 3, reason: 'over its budget' }),
    ],
    latest: { id: 'g1', title: 'Deep one', at: NOW - 4 * MIN },
    recent: [{ at: NOW - 10 * MIN, action: 'poked', node: 'g1', title: 'Deep one', cause: 'died' }],
};

test('the line says when anything under the parent last moved, and the tree lists each node', async () => {
    jest.setSystemTime(NOW);
    (fetch as jest.Mock).mockResolvedValue(withTree(2, TREE));
    render(<ChildWaitIndicator conversationId="parent" />);
    await flush();
    const line = screen.getByRole('status');
    expect(line).toHaveTextContent('Waiting for 2 children · You can keep chatting');
    expect(line).toHaveTextContent('latest activity 4m ago in “Deep one”');
    const toggle = screen.getByRole('button', { name: 'Show tree' });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByTestId('child-tree')).toBeNull();
    fireEvent.click(toggle);
    expect(screen.getByRole('button', { name: 'Hide tree' })).toHaveAttribute('aria-expanded', 'true');
    const rows = screen.getAllByTestId('child-tree-node');
    expect(rows.map(r => [r.getAttribute('data-node'), r.getAttribute('data-depth')]))
        .toEqual([['a', '1'], ['g1', '2'], ['b', '1']]);
    expect(rows[0]).toHaveTextContent('Avenue A · waiting on its children');
    expect(rows[1]).toHaveTextContent('Deep one · running · 4m ago · in a tool call (job_wait) · restarted 2×');
    expect(rows[2]).toHaveTextContent('Avenue B · did not deliver · no activity seen · restarted 3× · over its budget');
    expect(screen.getByTestId('child-tree-recent'))
        .toHaveTextContent('10m ago · restarted or reminded “Deep one” (died)');
    // The tree is not inside the live region: a poll does not re-announce it.
    expect(line).not.toContainElement(rows[0]);
});

test('children still working after every report keep the line up', async () => {
    jest.setSystemTime(NOW);
    (fetch as jest.Mock).mockResolvedValue(withTree(0, {
        nodes: [node('a', 'parent', 1, 'Avenue A', 'running'), node('b', 'parent', 1, 'Avenue B', 'reported')],
        latest: null, recent: [],
    }));
    render(<ChildWaitIndicator conversationId="parent" />);
    await flush();
    expect(screen.getByRole('status')).toHaveTextContent('1 child conversation is still working');
    // Control: nothing left working, nothing shown.
    (fetch as jest.Mock).mockResolvedValue(withTree(0, {
        nodes: [node('b', 'parent', 1, 'Avenue B', 'reported')], latest: null, recent: [],
    }));
    await act(async () => { jest.advanceTimersByTime(4000); });
    expect(screen.queryByRole('status')).toBeNull();
});

test('a malformed tree is ignored and the count still shows', async () => {
    (fetch as jest.Mock).mockResolvedValue(withTree(2, { nodes: 'nope' }));
    render(<ChildWaitIndicator conversationId="parent" />);
    await flush();
    expect(screen.getByRole('status')).toHaveTextContent('Waiting for 2 children');
    expect(screen.queryByRole('button')).toBeNull();
});
