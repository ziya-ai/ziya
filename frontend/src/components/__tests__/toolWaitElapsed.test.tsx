/**
 * @jest-environment jsdom
 *
 * The elapsed timer on a job_wait / shadow_wait block, through ToolBlock:
 * the placeholder chatApi writes must reach the header as a ticking timer,
 * and nothing else may grow one.
 */
jest.mock('marked', () => {
    const marked: any = (s: string) => s;
    Object.assign(marked, {
        parse: (s: string) => s, parseInline: (s: string) => s,
        setOptions: () => {}, use: () => {}, walkTokens: () => {},
    });
    return { marked, Tokens: {} };
});
jest.mock('uuid', () => ({ v4: () => 'test-uuid' }));

import React from 'react';
import { render, screen, act } from '@testing-library/react';
import { ToolBlock } from '../MarkdownRenderer';
import { StreamingProvider } from '../../context/StreamingContext';
import { runningBody, RUNNING_SENTINEL } from '../../utils/toolWaitTimer';

const NOW = Date.UTC(2026, 11, 24, 21, 30, 0);

const mount = (toolName: string, content: string, streaming = true) => render(
    <StreamingProvider isStreaming={streaming} isStreamingAny={streaming} currentConversationId="c1"
                       streamingConversations={new Set(streaming ? ['c1'] : [])}>
        <ToolBlock toolName={toolName} content={content} isDarkMode={true} />
    </StreamingProvider>,
);

beforeEach(() => {
    jest.useFakeTimers();
    jest.setSystemTime(NOW);
});
afterEach(() => jest.useRealTimers());

describe('wait tool elapsed timer', () => {
    it.each([
        ['mcp_job_wait|Job Wait|json'],
        ['mcp_shadow_wait|Shadow Wait|json'],
    ])('%s shows the time since the server start, and ticks', (toolName) => {
        const tool = toolName.split('|')[0];
        mount(toolName, runningBody(tool, NOW / 1000 - 754, NOW));
        const timer = screen.getByTestId('tool-wait-elapsed');
        expect(timer.textContent).toContain('12m 34s');
        act(() => { jest.advanceTimersByTime(3000); });
        expect(screen.getByTestId('tool-wait-elapsed').textContent).toContain('12m 37s');
    });

    it('keeps the body as the plain sentinel: the start line is not shown raw', () => {
        const { container } = mount('mcp_job_wait|Job Wait|json', runningBody('mcp_job_wait', NOW / 1000 - 5, NOW));
        expect(container.textContent).toContain(RUNNING_SENTINEL);
        expect(container.textContent).not.toContain('⏱ started');
    });

    it('is gone once the result has replaced the placeholder', () => {
        mount('mcp_job_wait|Job Wait|json', '{"ok": true, "reason": "exit", "exit_code": 0}');
        expect(screen.queryByTestId('tool-wait-elapsed')).toBeNull();
    });

    it('does not appear on another tool that is running', () => {
        const { container } = mount('mcp_file_read|File Read|text', RUNNING_SENTINEL);
        expect(container.textContent).toContain(RUNNING_SENTINEL);   // the block did render
        expect(screen.queryByTestId('tool-wait-elapsed')).toBeNull();
    });

    it('does not count up on a placeholder whose turn is no longer streaming', () => {
        const { container } = mount('mcp_job_wait|Job Wait|json',
            runningBody('mcp_job_wait', NOW / 1000 - 754, NOW), false);
        expect(container.textContent).toContain(RUNNING_SENTINEL);   // the block did render
        expect(screen.queryByTestId('tool-wait-elapsed')).toBeNull();
    });
});
