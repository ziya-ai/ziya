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
