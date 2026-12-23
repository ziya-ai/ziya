/**
 * @jest-environment jsdom
 *
 * ContextRecoveryCardView: what a person sees in place of the "too large"
 * error (design/context-overflow-recovery.md, Surfaces).  Asserted on the
 * rendered card: what was tried, the two destinations and their figures as
 * boxes change, which one is recommended, and what each button hands back.
 */
import React from 'react';
import { render, screen, fireEvent, within } from '@testing-library/react';
import '@testing-library/jest-dom';
// The view has no context imports; ContextRecoveryCard.tsx wires it to the app.
import { ContextRecoveryCardView } from '../ContextRecoveryCardView';
import { fileHeavy } from '../../utils/__tests__/contextRecoveryFixture';

const setup = (record = fileHeavy(), unresolved: number[] = []) => {
    const onResume = jest.fn();
    const onHandoff = jest.fn();
    render(<ContextRecoveryCardView record={record} unresolvedTurns={unresolved}
        onResume={onResume} onHandoff={onHandoff} />);
    return { onResume, onHandoff };
};
const pct = (id: string) => screen.getByTestId(id).textContent;

describe('ContextRecoveryCardView', () => {
    it('shows what was refused, what was tried, and the size after those steps', () => {
        setup();
        const nodes = within(screen.getByTestId('recovery-tried')).getAllByTestId('recovery-node');
        expect(nodes.map(n => n.getAttribute('data-kind'))).toEqual(
            ['sent', 'fold', 'tools_within_reach', 'resent']);
        // The request that was sent is the one that was refused.
        expect(nodes[0]).toHaveTextContent('1,090k');
        expect(nodes[0]).toHaveTextContent('refused');
        // The last node is a projection: the size once the steps are taken.
        // A resume takes them; nothing was re-sent or refused at that size.
        expect(nodes[3]).toHaveTextContent('After these');
        expect(nodes[3]).toHaveTextContent('1,020k');
        expect(nodes[3]).not.toHaveTextContent('refused');
        expect(nodes[3]).not.toHaveTextContent('Re-sent');
    });

    it('prices both destinations from the preselected boxes and marks the recommended one', () => {
        setup();
        expect(pct('recovery-resume-pct')).toBe('67%');
        expect(pct('recovery-handoff-pct')).toBe('52%');
        expect(screen.getByTestId('recovery-dest-resume')).toHaveAttribute('data-recommended', 'true');
        expect(screen.getByTestId('recovery-dest-handoff')).toHaveAttribute('data-recommended', 'false');
        // A file a person selected is never pre-checked.
        expect(screen.getByLabelText(/server\.py/)).not.toBeChecked();
        expect(screen.getByLabelText(/Remove 2 added files/)).toBeChecked();
    });

    it('a file box moves both figures; a mute box moves only resuming', () => {
        setup();
        fireEvent.click(screen.getByLabelText(/server\.py/));
        expect(pct('recovery-resume-pct')).toBe('53%');
        expect(pct('recovery-handoff-pct')).toBe('38%');
        fireEvent.click(screen.getByLabelText(/detour/));
        expect(pct('recovery-resume-pct')).toBe('51%');
        expect(pct('recovery-handoff-pct')).toBe('38%');
    });

    it('resuming is disabled while its projection does not fit', () => {
        setup();
        fireEvent.click(screen.getByLabelText(/Remove 2 added files/));
        fireEvent.click(screen.getByLabelText(/stack trace/));
        expect(pct('recovery-resume-pct')).toBe('102%');
        expect(screen.getByTestId('recovery-resume-button')).toBeDisabled();
        expect(screen.getByTestId('recovery-handoff-button')).not.toBeDisabled();   // 83%
    });

    it('each button hands back the choices that apply to it', () => {
        const { onResume, onHandoff } = setup();
        fireEvent.click(screen.getByLabelText(/chatApi\.ts/));
        fireEvent.click(screen.getByTestId('recovery-resume-button'));
        expect(onResume).toHaveBeenCalledWith(
            { removeAutoFiles: true, removeFiles: ['chatApi.ts'], muteTurns: [2] });
        fireEvent.click(screen.getByTestId('recovery-handoff-button'));
        // A continuation does not send earlier turns: nothing is muted for it.
        expect(onHandoff).toHaveBeenCalledWith(
            { removeAutoFiles: true, removeFiles: ['chatApi.ts'], muteTurns: [] });
        expect(screen.getByTestId('recovery-handoff-button')).toHaveTextContent('Hand off with 1 file');
    });

    it('a turn whose messages cannot be placed is shown but cannot be chosen', () => {
        setup(fileHeavy(), [3]);
        expect(screen.getByLabelText(/detour/)).toBeDisabled();
        expect(screen.getByLabelText(/stack trace/)).not.toBeDisabled();
    });

    it('marks the recommended destination with a pill and leads the reason with the spender in bold', () => {
        setup();
        const resume = screen.getByTestId('recovery-dest-resume');
        expect(within(resume).getByText('recommended')).toBeInTheDocument();
        expect(within(screen.getByTestId('recovery-dest-handoff')).queryByText('recommended')).toBeNull();
        const because = screen.getByTestId('recovery-because');
        expect(because.querySelector('b')?.textContent).toMatch(/^Files you selected are most of the prompt\./);
        // Each step node names what it did, not only its saving.
        const fold = within(screen.getByTestId('recovery-tried')).getAllByTestId('recovery-node')
            .find(n => n.getAttribute('data-kind') === 'fold')!;
        expect(fold).toHaveTextContent('Folded 9 older tool results');
    });

    it('says why, and names nothing as recommended when the record does not', () => {
        const r = fileHeavy();
        // The server names nothing only when one message dominates (or nothing fits).
        r.breakdown.dominant = 'one_message';
        r.recommendation = { destination: null, optionIds: [], because: 'one message is most of the prompt' };
        setup(r);
        expect(screen.getByTestId('recovery-because')).toHaveTextContent('One message is most of the prompt');
        expect(screen.getByTestId('recovery-dest-resume')).toHaveAttribute('data-recommended', 'false');
    });

    it('a second refusal shows every attempt and what was done about each', () => {
        const r = fileHeavy();
        r.attempts = [
            { iteration: 2, tokens: 1_100_000, outcome: 'refused', recovery: 'fold' },
            { iteration: 4, tokens: 1_095_000, outcome: 'refused', recovery: 'hold:mute+files' },
            ...r.attempts,
        ];
        setup(r);
        const nodes = within(screen.getByTestId('recovery-tried')).getAllByTestId('recovery-node');
        expect(nodes.map(n => n.getAttribute('data-kind'))).toEqual(
            ['sent', 'fold', 'sent', 'hold', 'sent', 'fold', 'tools_within_reach', 'resent']);
        expect(nodes[0]).toHaveTextContent('1,100k');
        expect(nodes[3]).toHaveTextContent('You chose');
        expect(nodes[3]).toHaveTextContent('muting, removing files');
        // The figures still come from the latest request.
        expect(nodes[4]).toHaveTextContent('1,090k');
        expect(pct('recovery-resume-pct')).toBe('67%');
    });
});

describe('ContextRecoveryCardView: results set aside by an earlier recovery', () => {
    it('names the step on the strip instead of showing its kind', () => {
        const r = fileHeavy();
        r.attempts = [{ iteration: 3, tokens: 1_100_000, outcome: 'refused', recovery: 'fold+fold_turn_results' }, ...r.attempts];
        setup(r);
        const strip = screen.getByTestId('recovery-tried');
        expect(strip).toHaveTextContent('Folded, Set aside results');
        expect(strip).not.toHaveTextContent('fold_turn_results');
    });
});
