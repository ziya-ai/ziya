/**
 * @jest-environment jsdom
 *
 * The composer's research chips can be turned off where they are shown:
 * each non-default chip has an × that names its selector, and the
 * Exhaustive strip has one that disarms.
 */
import React from 'react';
import { render, screen, fireEvent } from '@testing-library/react';
import '@testing-library/jest-dom';
import { ResearchComposerReminder } from '../ResearchComposerReminder';
import { DEFAULTS, SELECTORS, type ResearchSelectors } from '../../utils/researchMode';

const other = <K extends 'evidence' | 'posture' | 'output'>(k: K) =>
    (SELECTORS[k] as readonly string[]).find(v => v !== DEFAULTS[k]) as ResearchSelectors[K];

const mode = (patch: Partial<ResearchSelectors>): ResearchSelectors => ({ ...DEFAULTS, ...patch });

describe('ResearchComposerReminder', () => {
    it('renders nothing at the defaults', () => {
        const { container } = render(<ResearchComposerReminder mode={DEFAULTS} onReset={jest.fn()} />);
        expect(container).toBeEmptyDOMElement();
    });

    it('each chip has an × that resets its own selector', () => {
        const onReset = jest.fn();
        render(<ResearchComposerReminder onReset={onReset}
            mode={mode({ rigor: 'deep', output: other('output'), evidence: other('evidence') })} />);
        expect(screen.getByTestId('research-chip-rigor')).toHaveTextContent('Deep');
        expect(screen.getByTestId('research-chip-output')).toHaveTextContent(String(other('output')));
        expect(screen.queryByTestId('research-chip-posture')).toBeNull();
        fireEvent.click(screen.getByTestId('research-reset-output'));
        fireEvent.click(screen.getByTestId('research-reset-rigor'));
        fireEvent.click(screen.getByTestId('research-reset-evidence'));
        expect(onReset.mock.calls.map(c => c[0])).toEqual(['output', 'rigor', 'evidence']);
        expect(screen.getByTestId('research-reset-rigor')).toHaveAccessibleName('Turn off Deep');
    });

    it('the × is clickable although the tag row ignores the pointer', () => {
        render(<ResearchComposerReminder onReset={jest.fn()} mode={mode({ rigor: 'quick' })} />);
        expect(screen.getByTestId('research-reminder').style.pointerEvents).toBe('none');
        expect(screen.getByTestId('research-reset-rigor').style.pointerEvents).toBe('auto');
    });

    it('the Exhaustive strip disarms', () => {
        const onReset = jest.fn();
        render(<ResearchComposerReminder onReset={onReset} mode={mode({ rigor: 'exhaustive' })} />);
        expect(screen.getByTestId('research-reminder')).toHaveAttribute('data-rigor', 'exhaustive');
        fireEvent.click(screen.getByTestId('research-reset-armed'));
        expect(onReset).toHaveBeenCalledWith('armed');
    });

    it('without onReset the chips are shown with no ×', () => {
        render(<ResearchComposerReminder mode={mode({ rigor: 'deep' })} />);
        expect(screen.getByTestId('research-chip-rigor')).toHaveTextContent(/^Deep$/);
        expect(screen.queryByTestId('research-reset-rigor')).toBeNull();
    });
});
