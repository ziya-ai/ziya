/**
 * @jest-environment jsdom
 *
 * The recovery card's "Remove all N unreferenced files" box
 * (design/context-overflow-recovery.md, Surfaces): one box that checks
 * every selected file no turn has used.  Asserted on the rendered card and
 * on what the buttons hand back, since the box only fills removeFiles.
 */
import React from 'react';
import { render, screen, fireEvent } from '@testing-library/react';
import '@testing-library/jest-dom';
import { ContextRecoveryCardView } from '../ContextRecoveryCardView';
import { fileHeavy } from '../../utils/__tests__/contextRecoveryFixture';
import { option, unreferencedFiles } from '../../utils/contextRecovery';

/** fileHeavy plus a second never-referenced selected file. */
const twoUnreferenced = () => {
    const r = fileHeavy();
    option(r, 'remove_selected_files')!.items.push({ path: 'notes.md', tokens: 100_000, lastTouch: null });
    r.breakdown.filesSelected += 100_000;
    return r;
};

const setup = (record = twoUnreferenced()) => {
    const onResume = jest.fn();
    const onHandoff = jest.fn();
    render(<ContextRecoveryCardView record={record} onResume={onResume} onHandoff={onHandoff} />);
    return { onResume, onHandoff };
};
const pct = (id: string) => screen.getByTestId(id).textContent;
const bulk = () => screen.getByTestId('recovery-remove-unreferenced');
/** The button is pressed when every unreferenced file is set to be removed. */
const pressed = () => bulk().getAttribute('aria-pressed') === 'true';

describe('unreferencedFiles', () => {
    it('names the selected files with no last-referenced turn, and no added file', () => {
        expect(unreferencedFiles(twoUnreferenced()).map(i => i.path)).toEqual(['chatApi.ts', 'notes.md']);
        // written_b.py is an added file with no touch: it belongs to the added-files box.
        expect(unreferencedFiles(fileHeavy()).map(i => i.path)).toEqual(['chatApi.ts']);
    });

    it('is empty when the record offers no selected files', () => {
        const r = fileHeavy();
        r.options = r.options.filter(o => o.id !== 'remove_selected_files');
        expect(unreferencedFiles(r)).toEqual([]);
    });
});

describe('ContextRecoveryCardView: remove all unreferenced files', () => {
    it('is offered as an unpressed button, with the sum of what it would remove', () => {
        setup();
        expect(bulk().tagName).toBe('BUTTON');
        expect(screen.getByRole('button', { name: /Remove the 2 unreferenced files/ })).toBe(bulk());
        expect(pressed()).toBe(false);
        expect(bulk()).toHaveTextContent('−161k');
        expect(pct('recovery-resume-pct')).toBe('67%');
        expect(pct('recovery-handoff-pct')).toBe('62%');
    });

    it('checks every unreferenced file, leaves referenced ones, and moves both figures', () => {
        const { onResume, onHandoff } = setup();
        fireEvent.click(bulk());
        expect(pressed()).toBe(true);
        expect(screen.getByLabelText(/Remove chatApi\.ts/)).toBeChecked();
        expect(screen.getByLabelText(/Remove notes\.md/)).toBeChecked();
        expect(screen.getByLabelText(/Remove server\.py/)).not.toBeChecked();
        expect(pct('recovery-resume-pct')).toBe('51%');     // 670k - 161k
        expect(pct('recovery-handoff-pct')).toBe('46%');    // 620k - 161k
        fireEvent.click(screen.getByTestId('recovery-resume-button'));
        expect(onResume).toHaveBeenCalledWith(
            { removeAutoFiles: true, removeFiles: ['chatApi.ts', 'notes.md'], muteTurns: [2] });
        fireEvent.click(screen.getByTestId('recovery-handoff-button'));
        expect(onHandoff).toHaveBeenCalledWith(
            { removeAutoFiles: true, removeFiles: ['chatApi.ts', 'notes.md'], muteTurns: [] });
    });

    it('follows the per-file boxes: unchecked while any unreferenced file is kept', () => {
        setup();
        fireEvent.click(bulk());
        fireEvent.click(screen.getByLabelText(/Remove notes\.md/));
        expect(pressed()).toBe(false);
        // From a partial state the box completes the set without listing a path twice.
        fireEvent.click(bulk());
        expect(pressed()).toBe(true);
        expect(pct('recovery-resume-pct')).toBe('51%');
    });

    it('unchecking it keeps a referenced file the person chose to remove', () => {
        const { onResume } = setup();
        fireEvent.click(screen.getByLabelText(/Remove server\.py/));
        fireEvent.click(bulk());
        fireEvent.click(bulk());
        expect(screen.getByLabelText(/Remove chatApi\.ts/)).not.toBeChecked();
        expect(screen.getByLabelText(/Remove server\.py/)).toBeChecked();
        fireEvent.click(screen.getByTestId('recovery-resume-button'));
        expect(onResume).toHaveBeenCalledWith(
            { removeAutoFiles: true, removeFiles: ['server.py'], muteTurns: [2] });
    });

    it('is not shown for a single unreferenced file, whose own box already does it', () => {
        setup(fileHeavy());
        expect(screen.queryByTestId('recovery-remove-unreferenced')).toBeNull();
        expect(screen.getByLabelText(/Remove chatApi\.ts/)).toBeInTheDocument();
    });
});
