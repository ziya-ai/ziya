/**
 * @jest-environment jsdom
 *
 * The in-flight spinner must keep spinning while OTHER conversations stream.
 *
 * Reported: with parallel/background threads running, the spinner stuttered
 * and reset instead of spinning.  StreamedContent re-renders on every flush
 * of streamedContentMap for any conversation, and LoadingIndicator (with
 * ErrorDisplay and ConnectionLostAlert) was declared INSIDE its body: a new
 * component type per render, so React remounted the spinner on every
 * background chunk and its CSS animations restarted.  A remounted Alert also
 * forgot that the user had closed it.
 *
 * Two halves, both needed:
 *   - behaviour: re-rendering the hoisted indicator with the props a flush
 *     changes keeps the same DOM nodes (same node = animation untouched);
 *   - seam: StreamedContent declares no component inside its body and
 *     renders the hoisted one with its props.  Rendering StreamedContent
 *     itself needs the whole context stack, so this half is static.
 */
import * as fs from 'fs';
import * as path from 'path';
import React from 'react';
import { render } from '@testing-library/react';

jest.mock('../StopStreamButton', () => ({
    __esModule: true,
    default: ({ conversationId }: { conversationId: string }) =>
        <button data-testid="stop">{conversationId}</button>,
}));
jest.mock('../MarkdownRenderer', () => ({ __esModule: true, default: () => null }));
// uuid ships ESM only; jest cannot parse it (same workaround as the TaskCard tests).
jest.mock('uuid', () => ({ v4: () => 'uuid' }));

import { LoadingIndicator } from '../StreamedContent';

const SRC = fs.readFileSync(path.resolve(__dirname, '..', 'StreamedContent.tsx'), 'utf8');

const props = (over: Partial<React.ComponentProps<typeof LoadingIndicator>> = {}) => ({
    conversationId: 'c1', diffWait: undefined, isStreaming: true, hasStreamedContent: false,
    processingState: 'awaiting_model_response' as const, isTopToBottom: true, onStop: () => {},
    ...over,
});

describe('LoadingIndicator across background flushes', () => {
    it('keeps the same spinner nodes when the parent re-renders with changed props', () => {
        const { container, rerender } = render(<LoadingIndicator {...props()} />);
        const box = container.querySelector('.loading-indicator')!;
        const spin = container.querySelector('.anticon-loading')!;
        expect(box && spin).toBeTruthy();
        // What a flush of another conversation, or a state change here, varies.
        rerender(<LoadingIndicator {...props({ processingState: 'processing_tools', onStop: () => {} })} />);
        rerender(<LoadingIndicator {...props({ processingState: 'model_thinking', isTopToBottom: false })} />);
        expect(container.querySelector('.loading-indicator')).toBe(box);
        expect(container.querySelector('.anticon-loading')).toBe(spin);
        expect(container.textContent).toContain('Deep thinking');
        // Control: a genuinely different indicator (the diff-apply chip) does replace it.
        rerender(<LoadingIndicator {...props({
            diffWait: { remaining: 1, total: 2, remainingPaths: ['a/b.py'] } as any })} />);
        expect(container.querySelector('.loading-indicator')).toBeNull();
        expect(container.querySelector('[data-testid="diff-wait-chip"]')).toHaveTextContent('1 of 2 diffs');
    });

    it('shows Stop only before any content has arrived', () => {
        const { container, rerender } = render(<LoadingIndicator {...props()} />);
        expect(container.querySelector('[data-testid="stop"]')).toHaveTextContent('c1');
        rerender(<LoadingIndicator {...props({ hasStreamedContent: true })} />);
        expect(container.querySelector('[data-testid="stop"]')).toBeNull();
    });
});

describe('StreamedContent seam', () => {
    // A PascalCase const arrow at the component body's indent is a component
    // declared per render.  SCREAMING_CASE constants (new Set(...)) are not.
    const INLINE_COMPONENT = /^ {4}const [A-Z][a-z]\w* = (?:\(|React\.)/m;

    it('the pattern catches the shape that caused the stutter', () => {
        expect(INLINE_COMPONENT.test('    const LoadingIndicator = () => isWaitingForApply ? (() => {')).toBe(true);
        expect(INLINE_COMPONENT.test('    const ErrorDisplay = ({ message }: { message: string }) => (')).toBe(true);
        expect(INLINE_COMPONENT.test('        const TERMINAL = new Set([1]);')).toBe(false);
    });

    it('declares no component inside the StreamedContent body', () => {
        const body = SRC.slice(SRC.indexOf('export const StreamedContent'));
        expect(body.match(INLINE_COMPONENT)).toBeNull();
    });

    it('the three indicators are module-level and the spinner is rendered with its props', () => {
        const head = SRC.slice(0, SRC.indexOf('export const StreamedContent'));
        for (const name of ['LoadingIndicator', 'ErrorDisplay', 'ConnectionLostAlert']) {
            expect(head).toMatch(new RegExp(`const ${name}: React\\.FC`));
        }
        const call = SRC.indexOf('<LoadingIndicator conversationId={currentConversationId}');
        expect(call).toBeGreaterThan(0);
        const site = SRC.slice(call, call + 400);
        for (const prop of ['diffWait={diffWait}', 'isStreaming={streamingConversations.has(currentConversationId)}',
            'hasStreamedContent={hasStreamedContent}', 'processingState={processingState}',
            'isTopToBottom={isTopToBottom}', 'onStop={stopStreaming}']) {
            expect(site).toContain(prop);
        }
    });
});
