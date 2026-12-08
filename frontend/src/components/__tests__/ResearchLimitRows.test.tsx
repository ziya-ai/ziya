/**
 * @jest-environment jsdom
 *
 * The steppers for limits on child conversations
 * (design/research-modes.md, "Child limits").
 */
import React from 'react';
import { render, screen, fireEvent } from '@testing-library/react';
import '@testing-library/jest-dom';
import { ExhaustiveLimits, levelsNote, stepLimit } from '../ResearchLimitRows';

describe('stepLimit', () => {
    it('stops at both ends', () => {
        expect(stepLimit(2, 1, [1, 3])).toBe(3);
        expect(stepLimit(3, 1, [1, 3])).toBeNull();
        expect(stepLimit(1, -1, [1, 3])).toBeNull();
    });

    it('"no limit" sits above the highest number', () => {
        expect(stepLimit(16, 1, [0, 16])).toBe(0);
        expect(stepLimit(0, -1, [0, 16])).toBe(16);
        expect(stepLimit(0, 1, [0, 16])).toBeNull();
        expect(stepLimit(1, -1, [0, 16])).toBeNull();
    });

    it('the note says what a level count means', () => {
        expect(levelsNote(1)).toContain('cannot start their own');
        expect(levelsNote(3)).toContain('up to 3 levels down');
    });
});

describe('ExhaustiveLimits', () => {
    it('opens on the Exhaustive defaults and reports only what was changed', () => {
        const onChange = jest.fn();
        render(<ExhaustiveLimits onChange={onChange} />);
        expect(screen.getByTestId('research-limit-levels')).toHaveTextContent(/^5$/);
        expect(screen.getByTestId('research-limit-levels-inc')).toBeDisabled();
        expect(screen.getByTestId('research-limit-perRound')).toHaveTextContent('no limit');
        expect(screen.getByTestId('research-limit-row-perRound')).not.toHaveTextContent('up to');
        expect(onChange).not.toHaveBeenCalled();

        fireEvent.click(screen.getByTestId('research-limit-perRound-dec'));
        expect(onChange).toHaveBeenLastCalledWith({ perRound: '16' });
        expect(screen.getByTestId('research-limit-row-perRound')).toHaveTextContent(/up to\s*−\s*16/);

        fireEvent.click(screen.getByTestId('research-limit-levels-dec'));
        expect(onChange).toHaveBeenLastCalledWith({ perRound: '16', levels: '4' });
        expect(screen.getByTestId('research-limits-note')).toHaveTextContent('up to 4 levels down');
    });
});
