/**
 * @jest-environment jsdom
 *
 * The composer shows one research chip: the mode's name and how long it
 * lasts, each selector and its source in the tooltip, and an × that turns
 * the mode off.  The Exhaustive strip's × disarms.
 */
import React from 'react';
import { render, screen, fireEvent } from '@testing-library/react';
import '@testing-library/jest-dom';
import { ResearchComposerReminder } from '../ResearchComposerReminder';
import { DEFAULTS, PRESETS, selectorSources, type ResearchSelectors } from '../../utils/researchMode';

const mode = (patch: Partial<ResearchSelectors>): ResearchSelectors => ({ ...DEFAULTS, ...patch });

describe('ResearchComposerReminder', () => {
    it('renders nothing at the defaults', () => {
        const { container } = render(<ResearchComposerReminder mode={DEFAULTS} onReset={jest.fn()} />);
        expect(container).toBeEmptyDOMElement();
    });

    it('one chip for the whole mode, saying how long it lasts', () => {
        const onReset = jest.fn();
        const sources = selectorSources({ rigor: 'deep', evidence: 'cited' }, [{ posture: 'investigate' }, null, null]);
        render(<ResearchComposerReminder mode={PRESETS['Deep dive']} sources={sources} onReset={onReset} />);
        expect(screen.getAllByTestId('research-chip')).toHaveLength(1);
        // Part of it is kept, so it does not claim to lapse after this question.
        expect(screen.getByTestId('research-chip')).toHaveTextContent('Deep dive · 📌 this conversation');
        const details = screen.getByTestId('research-chip').getAttribute('title') || '';
        expect(details).toContain('Depth: Deep (this question)');
        expect(details).toContain('Action: Look only (this conversation)');
        fireEvent.click(screen.getByTestId('research-reset-mode'));
        expect(onReset).toHaveBeenCalledWith('mode');
        expect(screen.getByTestId('research-reset-mode')).toHaveAccessibleName('Turn off Deep dive');
    });

    it('a choice for one question says so', () => {
        render(<ResearchComposerReminder mode={mode({ rigor: 'quick' })}
            sources={selectorSources({ rigor: 'quick' }, [null, null, null])} />);
        expect(screen.getByTestId('research-chip')).toHaveTextContent(/^Quick · this question$/);
        expect(screen.queryByTestId('research-reset-mode')).toBeNull();   // no onReset, no ×
    });

    it('a project default names the project', () => {
        render(<ResearchComposerReminder mode={mode({ rigor: 'quick' })} onReset={jest.fn()}
            sources={selectorSources(null, [null, null, { rigor: 'quick' }])} />);
        expect(screen.getByTestId('research-chip')).toHaveTextContent('Quick · project default');
    });

    it('the chip and its × take the pointer although the row does not', () => {
        render(<ResearchComposerReminder onReset={jest.fn()} mode={mode({ rigor: 'quick' })} />);
        expect(screen.getByTestId('research-reminder').style.pointerEvents).toBe('none');
        expect(screen.getByTestId('research-chip').style.pointerEvents).toBe('auto');
        expect(screen.getByTestId('research-reset-mode').style.pointerEvents).toBe('auto');
    });

    it('the Exhaustive strip disarms', () => {
        const onReset = jest.fn();
        render(<ResearchComposerReminder onReset={onReset} mode={mode({ rigor: 'exhaustive' })} />);
        expect(screen.getByTestId('research-reminder')).toHaveAttribute('data-rigor', 'exhaustive');
        fireEvent.click(screen.getByTestId('research-reset-armed'));
        expect(onReset).toHaveBeenCalledWith('armed');
    });
});
