/** @jest-environment jsdom */
import React from 'react';
import { act, cleanup, render, screen } from '@testing-library/react';

const mockMessages = [{ id: 'm', role: 'human', content: 'hello', muted: false }];
const mockFolder = { folders: {}, checkedKeys: [], accurateTokenCounts: {}, getFolderTokenCount: () => 0 };
const mockList = { folders: [], folderFileSelections: {}, currentFolderId: null };
jest.mock('../../context/FolderContext', () => ({ useFolderContext: () => mockFolder }));
jest.mock('../../context/ActiveChatContext', () => ({ useActiveChat: () => ({
    currentMessages: mockMessages, currentConversationId: 'c', isStreaming: false,
}) }));
jest.mock('../../context/ConversationListContext', () => ({ useConversationList: () => mockList }));
jest.mock('../../context/ThemeContext', () => ({ useTheme: () => ({ isDarkMode: false }) }));
jest.mock('../../hooks/useResolvedModelPin', () => ({ useResolvedModelPin: () => ({ pin: null }) }));
jest.mock('../../hooks/useBench', () => ({ BENCH_CHANGED_EVENT: 'benchChanged', MCP_STATUS_CHANGED_EVENT: 'mcpStatusChanged' }));
jest.mock('../../api/handoffApi', () => ({ getHandoffState: async () => ({}) }));
jest.mock('antd', () => ({
    Tooltip: ({ children }: any) => <>{children}</>, Spin: () => null,
    Dropdown: ({ children }: any) => <>{children}</>, Modal: () => null,
    message: { error: jest.fn() },
}));

import { TokenCountDisplay } from '../TokenCountDisplay';

const ok = (data: unknown) => ({ ok: true, json: async () => data });
let mockTokenReply: () => any;
const tokenCalls = () => (global.fetch as jest.Mock).mock.calls.filter(([url]) => url === '/api/token-count');
const flush = async () => { await act(async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); }); };
const chatCounts = () => screen.getAllByText('chat', { exact: false })
    .filter(el => el.querySelector('.sw.chat'))
    .map(el => el.querySelector('span')!.textContent);
const mute = () => window.dispatchEvent(new CustomEvent('messagesMutedChanged', {
    detail: { conversationId: 'c', updatedMessages: mockMessages },
}));

beforeEach(() => {
    jest.useFakeTimers();
    jest.spyOn(console, 'warn').mockImplementation(() => {});
    jest.spyOn(console, 'debug').mockImplementation(() => {});
    jest.spyOn(console, 'log').mockImplementation(() => {});
    (global as any).ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
    mockTokenReply = () => Promise.resolve(ok({ token_count: 42 }));
    global.fetch = jest.fn((url: any) => url === '/api/token-count'
        ? mockTokenReply() : Promise.resolve(ok({}))) as any;
});
afterEach(() => {
    cleanup(); jest.clearAllTimers(); jest.useRealTimers(); jest.restoreAllMocks();
});

describe('TokenCountDisplay token-count response boundary', () => {
    it.each([
        ['absent', {}], ['null body', null], ['null count', { token_count: null }],
        ['string', { token_count: '42' }], ['boolean', { token_count: true }],
        ['object', { token_count: {} }], ['array', { token_count: [] }],
        ['NaN', { token_count: NaN }], ['infinity', { token_count: Infinity }],
        ['negative infinity', { token_count: -Infinity }], ['negative', { token_count: -1 }],
    ])('renders zero after %s, stays mounted, and accepts a later valid reply', async (_name, body) => {
        render(<TokenCountDisplay />);
        await flush();
        expect(chatCounts()).toEqual(['42']);
        const before = tokenCalls().length;
        mockTokenReply = () => Promise.resolve(ok(body));
        act(mute);
        await flush();
        expect(tokenCalls()).toHaveLength(before + 1);
        expect(chatCounts()).toEqual(['0']);
        await flush();
        expect(tokenCalls()).toHaveLength(before + 1); // no error-boundary remount/refetch
        mockTokenReply = () => Promise.resolve(ok({ token_count: 1234 }));
        act(mute);
        await flush();
        expect(tokenCalls()).toHaveLength(before + 2); // failed request was removed from the map
        expect(chatCounts()).toEqual([(1234).toLocaleString()]);
    });

    it.each([0, 42, 1234, 12.5])('preserves the valid count %s', async count => {
        mockTokenReply = () => Promise.resolve(ok({ token_count: count }));
        render(<TokenCountDisplay />);
        await flush();
        expect(tokenCalls()).toHaveLength(1);
        expect(chatCounts()).toEqual([count.toLocaleString()]);
    });

    it.each(['network', 'json', 'http', 'http-json', 'sync'])('handles %s failure for concurrent callers and cleans up', async kind => {
        render(<><TokenCountDisplay /><TokenCountDisplay /></>);
        await flush();
        expect(tokenCalls()).toHaveLength(1);
        expect(chatCounts()).toEqual(['42', '42']);
        let finish!: (value: any) => void;
        const pending = new Promise(resolve => { finish = resolve; });
        mockTokenReply = () => {
            if (kind === 'sync') throw new Error('sync fetch failure');
            return pending.then(() => {
                if (kind === 'network') throw new Error('network failure');
                return { ok: kind === 'json', json: async () => {
                    if (kind === 'json' || kind === 'http-json') throw new Error('bad JSON');
                    return { detail: 'HTTP failure' };
                } };
            });
        };
        act(mute); // both mounted components subscribe; same key, same in-flight request
        expect(tokenCalls()).toHaveLength(kind === 'sync' ? 3 : 2);
        finish(null);
        await flush();
        expect(chatCounts()).toEqual(['0', '0']);
        mockTokenReply = () => Promise.resolve(ok({ token_count: 99 }));
        const before = tokenCalls().length;
        act(mute);
        await flush();
        expect(tokenCalls()).toHaveLength(before + 1);
        expect(chatCounts()).toEqual(['99', '99']);
    });
});
