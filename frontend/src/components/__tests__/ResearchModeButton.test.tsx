/**
 * @jest-environment jsdom
 *
 * The mode button beside Send: named modes first, the four selectors under
 * Customize, and a choice for the next question unless it is kept
 * (design/research-modes.md, "Composer mode control").
 */
import React from 'react';
import { render, screen, fireEvent } from '@testing-library/react';
import '@testing-library/jest-dom';
import {
    DEFAULTS, PRESETS, type ModeSource, type ResearchSelectors, type SelectorKey,
} from '../../utils/researchMode';

const NO_SOURCES = { rigor: 'default', evidence: 'default', posture: 'default', output: 'default' } as
    Record<SelectorKey, ModeSource>;

const mockHandle = {
    mode: { ...DEFAULTS } as ResearchSelectors, armed: false, keptHere: false,
    sources: { ...NO_SOURCES }, choose: jest.fn(), arm: jest.fn(),
};
jest.mock('../../hooks/useResearchMode', () => ({ useResearchMode: () => mockHandle }));
// eslint-disable-next-line import/first
import { ResearchModeButton } from '../ResearchModeButton';

beforeEach(() => {
    mockHandle.mode = { ...DEFAULTS };
    mockHandle.sources = { ...NO_SOURCES };
    mockHandle.keptHere = false;
    mockHandle.choose.mockClear();
});

const openMenu = () => fireEvent.click(screen.getByTestId('research-mode-button'));
// antd puts data-testid on the checkbox's <input>; allow for a wrapper too.
const box = (id: string) => {
    const el = screen.getByTestId(id);
    return el.tagName === 'INPUT' ? el : el.querySelector('input')!;
};

describe('ResearchModeButton', () => {
    it('reads Standard at the defaults and names a mode otherwise', () => {
        const { rerender } = render(<ResearchModeButton />);
        expect(screen.getByTestId('research-mode-button')).toHaveTextContent('Standard ▾');
        mockHandle.mode = { ...PRESETS.RCA };
        rerender(<ResearchModeButton />);
        expect(screen.getByTestId('research-mode-button')).toHaveTextContent('Root cause ▾');
    });

    it('a named mode is for the next question unless kept', () => {
        render(<ResearchModeButton />);
        openMenu();
        expect(screen.getByTestId('research-preset-exhaustive')).toBeInTheDocument();
        fireEvent.click(screen.getByTestId('research-preset-Quick take'));
        // Nothing is kept, its Look only included.
        expect(mockHandle.choose).toHaveBeenCalledWith(PRESETS['Quick take'], false, false);
    });

    it('opens with the box checked when this conversation keeps a mode', () => {
        mockHandle.keptHere = true;
        render(<ResearchModeButton />);
        openMenu();
        fireEvent.click(screen.getByTestId('research-preset-Deep dive'));
        expect(mockHandle.choose).toHaveBeenCalledWith(PRESETS['Deep dive'], true, false);
    });

    it('Customize shows each selector with three values', () => {
        render(<ResearchModeButton />);
        openMenu();
        fireEvent.click(screen.getByTestId('research-customize'));
        for (const key of ['rigor', 'evidence', 'posture', 'output']) {
            expect(screen.getByTestId(`research-custom-${key}`)).toBeInTheDocument();
        }
        fireEvent.click(screen.getByText('Look only'));
        expect(mockHandle.choose).toHaveBeenCalledWith({ ...DEFAULTS, posture: 'investigate' }, false, false);
    });

    it('at Deep, Customize shows the child limits as "up to", and a step is a choice', () => {
        mockHandle.mode = { ...DEFAULTS, rigor: 'deep' };
        render(<ResearchModeButton />);
        openMenu();
        fireEvent.click(screen.getByTestId('research-customize'));
        expect(screen.getByTestId('research-limit-row-perRound')).toHaveTextContent(/Per round\s*up to/);
        expect(screen.getByTestId('research-limit-perRound')).toHaveTextContent(/^6$/);
        expect(screen.getByTestId('research-limit-levels')).toHaveTextContent(/^1$/);
        expect(screen.getByTestId('research-limits')).toHaveTextContent('cannot start their own');
        expect(screen.getByTestId('research-limit-levels-dec')).toBeDisabled();
        expect(screen.queryByTestId('research-limits-reset')).toBeNull();        // nothing to reset
        fireEvent.click(screen.getByTestId('research-limit-levels-inc'));
        expect(mockHandle.choose).toHaveBeenLastCalledWith({ ...DEFAULTS, rigor: 'deep', levels: '2' }, false, false);
    });

    it('a limit stepped back to its default is dropped, and Reset clears them all', () => {
        mockHandle.mode = { ...DEFAULTS, rigor: 'deep', levels: '2', perRound: '4' };
        render(<ResearchModeButton />);
        openMenu();
        fireEvent.click(screen.getByTestId('research-customize'));
        expect(screen.getByTestId('research-limits')).toHaveTextContent('up to 2 levels down');
        fireEvent.click(screen.getByTestId('research-limit-levels-dec'));
        expect(mockHandle.choose).toHaveBeenLastCalledWith({ ...DEFAULTS, rigor: 'deep', perRound: '4' }, false, false);
        fireEvent.click(screen.getByTestId('research-limits-reset'));
        expect(mockHandle.choose).toHaveBeenLastCalledWith({ ...DEFAULTS, rigor: 'deep' }, false, false);
    });

    it('no child limits below Deep', () => {
        render(<ResearchModeButton />);
        openMenu();
        fireEvent.click(screen.getByTestId('research-customize'));
        expect(screen.getByTestId('research-custom-rigor')).toBeInTheDocument();   // control: the view is open
        expect(screen.queryByTestId('research-limits')).toBeNull();
    });

    it('the Action box appears for a restricted Action and can be unchecked', () => {
        mockHandle.mode = { ...DEFAULTS, posture: 'investigate' };
        mockHandle.sources = { ...NO_SOURCES, posture: 'conversation' };
        mockHandle.keptHere = true;
        render(<ResearchModeButton />);
        openMenu();
        fireEvent.click(screen.getByTestId('research-keep'));      // unkeep the rest
        expect(screen.getByText('Keep Look only for this conversation')).toBeInTheDocument();
        fireEvent.click(screen.getByTestId('research-keep-action'));
        expect(mockHandle.choose).toHaveBeenLastCalledWith(mockHandle.mode, false, false);
    });

    // 2026-12-06: after Look only was unkept, the box reopened checked, so
    // unchecking it changed nothing and checking it was not possible.
    it('an Action held for this question only opens unchecked, and checking it keeps it', () => {
        mockHandle.mode = { ...DEFAULTS, posture: 'investigate' };
        mockHandle.sources = { ...NO_SOURCES, posture: 'question' };
        render(<ResearchModeButton />);
        openMenu();
        expect(box('research-keep-action')).not.toBeChecked();
        fireEvent.click(screen.getByTestId('research-keep-action'));
        expect(mockHandle.choose).toHaveBeenLastCalledWith(mockHandle.mode, false, true);
        expect(screen.getByTestId('research-mode-now')).toHaveTextContent('Look only · this question');
    });

    it('Keep opens unchecked while part of the mode is for this question only', () => {
        mockHandle.mode = { ...PRESETS['Deep dive'] };
        mockHandle.sources = { rigor: 'question', evidence: 'question', posture: 'conversation', output: 'default' };
        mockHandle.keptHere = true;                                  // only Action is kept
        render(<ResearchModeButton />);
        openMenu();
        expect(box('research-keep')).not.toBeChecked();
        expect(box('research-keep-action')).toBeChecked();
    });

    it('no Action box for an Action that is a folder or project default', () => {
        mockHandle.mode = { ...DEFAULTS, posture: 'investigate' };
        mockHandle.sources = { ...NO_SOURCES, posture: 'folder' };
        render(<ResearchModeButton />);
        openMenu();
        expect(screen.getByTestId('research-keep')).toBeInTheDocument();       // control: menu is open
        expect(screen.queryByTestId('research-keep-action')).toBeNull();
        expect(screen.getByTestId('research-mode-now')).toHaveTextContent('Look only · folder default');
    });
});
