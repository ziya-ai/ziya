/**
 * @jest-environment jsdom
 *
 * ContextRecoveryCardView recommends a destination from the boxes as they
 * stand, not from the server's pick priced on its preselection.  A
 * destination that no longer fits is never marked recommended.
 */
import React from 'react';
import { render, screen, fireEvent, within } from '@testing-library/react';
import '@testing-library/jest-dom';
import { ContextRecoveryCardView } from '../ContextRecoveryCardView';
import { fileHeavy } from '../../utils/__tests__/contextRecoveryFixture';
import type { RecoveryRecord } from '../../utils/contextRecovery';

const setup = (record: RecoveryRecord, unresolved: number[] = []) =>
    render(<ContextRecoveryCardView record={record} unresolvedTurns={unresolved}
        onResume={jest.fn()} onHandoff={jest.fn()} />);
const rec = (id: string) => screen.getByTestId(id).getAttribute('data-recommended');
const pill = (id: string) => within(screen.getByTestId(id)).queryByText('recommended');

/** Same record, but chat is the spender, so a continuation may be recommended. */
const chatHeavy = (): RecoveryRecord => {
    const r = fileHeavy();
    r.breakdown.dominant = 'chat';
    return r;
};

describe('live recommendation', () => {
    it('keeps the server pick while it still fits, with no extra note', () => {
        setup(chatHeavy());
        expect(rec('recovery-dest-resume')).toBe('true');
        expect(pill('recovery-dest-resume')).not.toBeNull();
        expect(screen.queryByTestId('recovery-live-note')).toBeNull();
    });

    it('moves to handing off once resuming no longer fits and the continuation does', () => {
        setup(chatHeavy());
        // Keeping the added files: resume 980k > 950k; continuation 830k fits.
        fireEvent.click(screen.getByLabelText(/Remove 2 added files/));
        expect(screen.getByTestId('recovery-resume-pct')).toHaveTextContent('98%');
        expect(rec('recovery-dest-resume')).toBe('false');
        expect(pill('recovery-dest-resume')).toBeNull();
        expect(rec('recovery-dest-handoff')).toBe('true');
        expect(pill('recovery-dest-handoff')).not.toBeNull();
        expect(screen.getByTestId('recovery-live-note')).toHaveTextContent('a new conversation would start at 83%');
    });

    it('recommends nothing when neither fits', () => {
        const r = chatHeavy();
        r.fitTokens = 800_000;
        setup(r);
        fireEvent.click(screen.getByLabelText(/Remove 2 added files/));
        expect(rec('recovery-dest-resume')).toBe('false');
        expect(rec('recovery-dest-handoff')).toBe('false');
        expect(screen.queryByText('recommended')).toBeNull();
        expect(screen.getByTestId('recovery-live-note')).toHaveTextContent('Neither is recommended');
    });

    it('does not recommend a continuation when files are the spender, even if it fits', () => {
        setup(fileHeavy());
        fireEvent.click(screen.getByLabelText(/Remove 2 added files/));
        expect(rec('recovery-dest-resume')).toBe('false');
        expect(rec('recovery-dest-handoff')).toBe('false');
    });

    it('drops the pill when a preselected mute cannot be placed here', () => {
        // Fit just above the preselected projection: losing turn 2's mute (40k) breaks it.
        const r = chatHeavy();
        r.fitTokens = 680_000;
        r.destinations.handoff!.projectedWithNoFiles = 400_000; // continuation too large as well
        setup(r, [2]);
        expect(screen.getByTestId('recovery-resume-pct')).toHaveTextContent('71%');
        expect(rec('recovery-dest-resume')).toBe('false');
        expect(screen.queryByText('recommended')).toBeNull();
    });

    it('takes the server null for one dominant message, whatever the boxes say', () => {
        const r = fileHeavy();
        r.breakdown.dominant = 'one_message';
        r.recommendation = { destination: null, optionIds: [], because: 'one message is most of the prompt' };
        setup(r);
        expect(screen.queryByText('recommended')).toBeNull();
        expect(screen.queryByTestId('recovery-live-note')).toBeNull();
    });
});
