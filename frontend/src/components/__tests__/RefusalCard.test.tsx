/**
 * @jest-environment jsdom
 *
 * RefusalCardView: what a person sees when the provider's safety classifier
 * declined a request or stopped a response (design/refusal-diagnostics.md).
 * Rendered from records the server builds (refusalRecordFixture.json, pinned
 * by tests/test_refusal_record.py).
 *
 * Before this the same refusal was a collapsed "Warning Details (Click to
 * expand)" block holding one sentence.
 */
import React from 'react';
import { render, screen, fireEvent, within } from '@testing-library/react';
import '@testing-library/jest-dom';
// The view has no context imports; RefusalCard.tsx wires it to the app.
import { RefusalCardView } from '../RefusalCardView';
import type { RefusalRecord } from '../../utils/refusalRecord';
import fixture from '../../utils/__tests__/refusalRecordFixture.json';

const rec = (name: keyof typeof fixture): RefusalRecord => JSON.parse(JSON.stringify(fixture[name]));
const nodeKinds = () => within(screen.getByTestId('refusal-strip'))
    .getAllByTestId('refusal-node').map(el => el.getAttribute('data-kind'));
const DOCS = 'https://platform.claude.com/docs/en/build-with-claude/refusals-and-fallback';

describe('RefusalCardView', () => {
    it('the reported case: says what stopped it, where, and what the provider said, without a click', () => {
        render(<RefusalCardView record={rec('reasoning')} />);
        expect(screen.getByTestId('refusal-headline')).toHaveTextContent("Stopped by the provider's safety classifier");
        expect(screen.getByTestId('refusal-category')).toHaveTextContent('cyber');
        expect(screen.getByTestId('refusal-when')).toHaveTextContent(
            'The response was stopped 10 s in, while the model was reasoning; no answer text was produced.');
        expect(nodeKinds()).toEqual(['sent', 'reasoning', 'stopped']);
        // Visible, not behind a collapsed block.
        expect(screen.getByTestId('refusal-explanation')).toBeVisible();
        const link = within(screen.getByTestId('refusal-explanation')).getByRole('link');
        expect(link).toHaveAttribute('href', DOCS);       // the sentence's full stop is not part of it
        expect(screen.getByTestId('refusal-meaning')).toHaveTextContent('could enable cyber harm');
        expect(screen.getByTestId('refusal-meaning')).toHaveTextContent('Benign security work can also trigger');
        expect(screen.getByTestId('refusal-sent')).toHaveTextContent('143 tool definitions');
        expect(screen.getByTestId('refusal-new')).toHaveTextContent('first request of the conversation');
    });

    it('the footer says what was retried, what is billed and which request it was', () => {
        render(<RefusalCardView record={rec('reasoning')} />);
        const footer = screen.getByTestId('refusal-footer');
        expect(footer).toHaveTextContent('Ziya did not retry');
        expect(footer).toHaveTextContent('output already streamed');
        expect(footer).toHaveTextContent('2,105 input, 583,193 written to cache, 120 output tokens');
        expect(footer).toHaveTextContent('us.anthropic.claude-fable-5-2 via bedrock');
        expect(screen.getByTestId('refusal-request-id')).toHaveTextContent('req-123');
    });

    it('each action that Ziya can perform has a control; the rest are advice', () => {
        const onEdit = jest.fn(), onMuteTurn = jest.fn(), onCopy = jest.fn();
        render(<RefusalCardView record={rec('reasoning')} onEdit={onEdit} onMuteTurn={onMuteTurn} onCopy={onCopy} />);
        const items = within(screen.getByTestId('refusal-actions')).getAllByRole('listitem');
        expect(items.map(li => li.getAttribute('data-action'))).toEqual(
            ['rephrase', 'switch_model', 'mute_exchange', 'report']);
        fireEvent.click(screen.getByRole('button', { name: 'Edit my message' }));
        fireEvent.click(screen.getByRole('button', { name: 'Mute this turn' }));
        fireEvent.click(screen.getByRole('button', { name: 'Copy details' }));
        expect([onEdit, onMuteTurn, onCopy].map(f => f.mock.calls.length)).toEqual([1, 1, 1]);
        expect(within(items[1]).queryByRole('button')).toBeNull();
    });

    it('offers no control it has no handler for', () => {
        render(<RefusalCardView record={rec('reasoning')} />);
        expect(screen.queryAllByRole('button')).toHaveLength(0);
        expect(screen.getByTestId('refusal-actions')).toHaveTextContent('Send it to a different model');
    });

    it('shows the reasoning that streamed only when the record points at it', () => {
        const { rerender } = render(<RefusalCardView record={rec('reasoning')} reasoning={<p>weighing the request</p>} />);
        expect(screen.queryByTestId('refusal-reasoning')).toBeNull();
        const withTrace = { ...rec('reasoning'), reasoning: { turnId: '4wt3c94', blocks: 1 } };
        rerender(<RefusalCardView record={withTrace} reasoning={<p>weighing the request</p>} />);
        expect(screen.getByTestId('refusal-reasoning')).toHaveTextContent('Reasoning before the stop');
        expect(screen.getByTestId('refusal-reasoning')).toHaveTextContent('weighing the request');
    });

    it('after tool rounds it names what the last round added, and leads with muting the turn', () => {
        render(<RefusalCardView record={rec('afterTools')} onMuteTurn={() => undefined} />);
        expect(screen.getByTestId('refusal-headline')).toHaveTextContent('Declined by');
        expect(nodeKinds()).toEqual(['sent', 'stopped']);
        expect(screen.getByTestId('refusal-new')).toHaveTextContent('mcp_fetch (5,000 characters)');
        const first = within(screen.getByTestId('refusal-actions')).getAllByRole('listitem')[0];
        expect(first).toHaveAttribute('data-action', 'mute_exchange');
        expect(screen.getByTestId('refusal-footer')).toHaveTextContent('is not billed');
    });

    it('points at the partial response it kept, and says when that is muted', () => {
        const r = { ...rec('midAnswer'), partial: { muted: true } };
        render(<RefusalCardView record={r} />);
        expect(nodeKinds()).toEqual(['sent', 'reasoning', 'answer', 'stopped']);
        expect(screen.getByTestId('refusal-partial')).toHaveTextContent('muted so it is not sent with later turns');
    });

    it('a record with no category or explanation shows neither section', () => {
        render(<RefusalCardView record={rec('ladder')} />);
        expect(screen.getByTestId('refusal-headline')).toHaveTextContent('Declined by the model provider');
        expect(screen.queryByTestId('refusal-category')).toBeNull();
        expect(screen.queryByTestId('refusal-explanation')).toBeNull();
        expect(screen.queryByTestId('refusal-meaning')).toBeNull();
        expect(nodeKinds()).toEqual(['retried', 'sent', 'stopped']);
        expect(screen.getByTestId('refusal-footer')).toHaveTextContent('retried 2 times');
    });

    it('muted: one line the collapsed-message rule keeps visible, with an unmute control', () => {
        const onUnmute = jest.fn();
        render(<RefusalCardView record={rec('reasoning')} muted onUnmute={onUnmute} />);
        expect(screen.queryByTestId('refusal-card')).toBeNull();
        const row = screen.getByTestId('refusal-card-muted');
        // index.css hides every child of .message.muted-collapsed but .message-header.
        expect(row).toHaveClass('message-header');
        expect(row).toHaveTextContent('cyber');
        fireEvent.click(within(row).getByRole('button', { name: 'Unmute' }));
        expect(onUnmute).toHaveBeenCalledTimes(1);
    });
});
