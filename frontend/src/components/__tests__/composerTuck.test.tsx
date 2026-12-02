/**
 * @jest-environment jsdom
 *
 * Composer tuck: hide the message box (and the status strip that rides with
 * it), in regular and full-screen view; one faint control brings it back.
 *
 * Seams under test:
 *  - hook <-> localStorage (the tucked state survives a reload)
 *  - SendChatContainer -> hook, over COMPOSER_SHOW_EVENT (a tucked composer
 *    comes back when it has an error / continue button / feedback status)
 *  - tucked class -> stylesheet hides the dock without unmounting it
 *  - App.tsx mounts the hook, both controls, the class and the shortcut
 *
 * Red until hooks/useComposerTuck.ts, the theme-tokens.css block and the
 * App.tsx / SendChatContainer.tsx wiring are applied.
 */
import React from 'react';
import * as fs from 'fs';
import * as path from 'path';
import { render, screen, fireEvent, act } from '@testing-library/react';
import {
    useComposerTuck, requestComposerShow,
    COMPOSER_TUCKED_KEY, COMPOSER_TUCKED_CLASS, COMPOSER_SHOW_EVENT,
} from '../../hooks/useComposerTuck';

const read = (rel: string) => fs.readFileSync(path.join(__dirname, '..', '..', rel), 'utf8');

const Probe: React.FC = () => {
    const t = useComposerTuck();
    return (
        <>
            <button data-testid="tuck" onClick={t.tuck} />
            <button data-testid="show" onClick={t.show} />
            <button data-testid="toggle" onClick={t.toggle} />
            <span data-testid="state">{String(t.tucked)}</span>
            <div className={`ziya-composer-dock${t.tucked ? ` ${COMPOSER_TUCKED_CLASS}` : ''}`}>
                <div data-testid="editor" contentEditable suppressContentEditableWarning />
            </div>
        </>
    );
};

const state = () => screen.getByTestId('state').textContent;

beforeEach(() => localStorage.clear());

describe('useComposerTuck', () => {
    it('starts shown, tucks, shows and toggles', () => {
        render(<Probe />);
        expect(state()).toBe('false');
        fireEvent.click(screen.getByTestId('tuck'));
        expect(state()).toBe('true');
        fireEvent.click(screen.getByTestId('show'));
        expect(state()).toBe('false');
        fireEvent.click(screen.getByTestId('toggle'));
        expect(state()).toBe('true');
        fireEvent.click(screen.getByTestId('toggle'));
        expect(state()).toBe('false');
    });

    it('persists the tucked state and restores it on the next mount', () => {
        const first = render(<Probe />);
        fireEvent.click(screen.getByTestId('tuck'));
        expect(localStorage.getItem(COMPOSER_TUCKED_KEY)).toBe('true');
        first.unmount();

        render(<Probe />);
        expect(state()).toBe('true');
        fireEvent.click(screen.getByTestId('show'));
        expect(localStorage.getItem(COMPOSER_TUCKED_KEY)).toBe('false');
    });

    it('requestComposerShow brings a tucked composer back', () => {
        render(<Probe />);
        fireEvent.click(screen.getByTestId('tuck'));
        act(() => requestComposerShow());
        expect(state()).toBe('false');
        // Already shown: the request is a no-op, not a toggle.
        act(() => requestComposerShow());
        expect(state()).toBe('false');
    });

    it('focuses the editor when the user brings the composer back, not when it returns by itself', () => {
        render(<Probe />);
        const editor = screen.getByTestId('editor');
        editor.setAttribute('contenteditable', 'true');
        // jsdom only focuses elements it considers focusable.
        editor.setAttribute('tabindex', '0');

        fireEvent.click(screen.getByTestId('tuck'));
        fireEvent.click(screen.getByTestId('show'));
        expect(document.activeElement).toBe(editor);

        editor.blur();
        fireEvent.click(screen.getByTestId('tuck'));
        act(() => requestComposerShow());
        expect(state()).toBe('false');
        expect(document.activeElement).not.toBe(editor);
    });
});

describe('composer tuck stylesheet', () => {
    // Comments are stripped first: one sitting before a rule would otherwise
    // be read as part of that rule's selector.
    const css = read('styles/theme-tokens.css').replace(/\/\*[\s\S]*?\*\//g, '');
    const blocks = (selectorRe: RegExp): string => {
        const out: string[] = [];
        const re = /([^{}]+)\{([^{}]*)\}/g;
        let m: RegExpExecArray | null;
        while ((m = re.exec(css)) !== null) {
            if (m[1].split(',').map(s => s.trim()).some(s => selectorRe.test(s))) out.push(m[2]);
        }
        return out.join(';');
    };

    it('hides the tucked dock (not unmounted, so the draft survives)', () => {
        expect(blocks(/^\.ziya-composer-dock\.ziya-composer-tucked$/)).toMatch(/display:\s*none/);
    });

    it('the tuck control adds no height to the composer', () => {
        expect(blocks(/^\.ziya-composer-tuck-row$/)).toMatch(/height:\s*0/);
        expect(blocks(/^\.ziya-composer-tuck$/)).toMatch(/position:\s*absolute/);
    });

    it('the restore control is pinned to the chat pane corner in every layout', () => {
        const base = blocks(/^\.ziya-composer-restore$/);
        expect(base).toMatch(/position:\s*fixed/);
        expect(base).toMatch(/left:\s*calc\(var\(--folder-panel-width\)/);
        expect(blocks(/^\.ziya-composer-restore\.panel-collapsed$/)).toMatch(/left:\s*8px/);
        expect(blocks(/^body\.ziya-fullscreen-view \.ziya-composer-restore$/)).toMatch(/left:\s*8px/);
    });
});

describe('wiring', () => {
    const app = read('components/App.tsx');
    const send = read('components/SendChatContainer.tsx');

    it.each([
        'useComposerTuck(',
        'data-testid="composer-tuck"',
        'data-testid="composer-restore"',
        "e.key === 'H'",
        'composerTuck.toggle',
    ])('App.tsx contains %s', needle => {
        expect(app).toContain(needle);
    });

    it('the shortcut handler and the restore control each appear once', () => {
        // A doubled apply once left two of each: two restore buttons stacked
        // on the same spot, and the shortcut handled twice per keypress.
        expect(app.split("e.key === 'H'").length - 1).toBe(1);
        expect(app.split('data-testid="composer-restore"').length - 1).toBe(1);
    });

    it('both message orders use the tuck-aware dock and carry the tuck control', () => {
        // No dock is left with the bare class: each goes through composerDockClass.
        expect(app).not.toContain('className="ziya-composer-dock"');
        expect(app.split('className={composerDockClass}').length - 1).toBe(2);
        expect(app.split('{composerTuckControl}').length - 1).toBe(2);
        expect(app).toContain(COMPOSER_TUCKED_CLASS);
    });

    it('SendChatContainer asks for the composer back when it has something to show', () => {
        expect(send).toContain('requestComposerShow()');
        const effect = send.slice(send.indexOf('requestComposerShow()') - 200, send.indexOf('requestComposerShow()') + 120);
        for (const dep of ['throttlingError', 'showContinueButton', 'feedbackStatus']) {
            expect(effect).toContain(dep);
        }
        expect(COMPOSER_SHOW_EVENT).toBe('ziya:composer-show');
    });
});
