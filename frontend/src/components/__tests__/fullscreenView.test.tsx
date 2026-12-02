/**
 * @jest-environment jsdom
 *
 * Full-screen view: the conversation alone, one exit control.
 *
 * Seams under test:
 *  - hook -> <body> class (the stylesheet keys on it, nothing else does)
 *  - body class -> every piece of chrome hidden, composer un-pinned
 *  - App.tsx mounts the hook, an enter control and an exit control
 *  - native fullscreen ending (browser Esc) ends the view
 *
 * Red until hooks/useFullscreenView.ts, the theme-tokens.css block and the
 * App.tsx wiring are applied.
 */
import React from 'react';
import * as fs from 'fs';
import * as path from 'path';
import { render, screen, fireEvent, act } from '@testing-library/react';
import {
    useFullscreenView, FULLSCREEN_VIEW_CLASS, escapeIsClaimed,
} from '../../hooks/useFullscreenView';

const read = (rel: string) => fs.readFileSync(path.join(__dirname, '..', '..', rel), 'utf8');

const Probe: React.FC = () => {
    const v = useFullscreenView();
    return (
        <>
            <button data-testid="toggle" onClick={v.toggle} />
            <button data-testid="exit" onClick={v.exit} />
            <span data-testid="state">{String(v.active)}</span>
            <textarea data-testid="field" />
        </>
    );
};

const state = () => screen.getByTestId('state').textContent;
const setFullscreenElement = (el: Element | null) =>
    Object.defineProperty(document, 'fullscreenElement', { configurable: true, get: () => el });

afterEach(() => {
    setFullscreenElement(null);
    delete (document.documentElement as any).requestFullscreen;
    delete (document as any).exitFullscreen;
    document.querySelectorAll('.ant-modal-wrap').forEach(n => n.remove());
});

describe('useFullscreenView', () => {
    it('toggles the body class the stylesheet keys on, and clears it on unmount', () => {
        const { unmount } = render(<Probe />);
        expect(document.body.classList.contains(FULLSCREEN_VIEW_CLASS)).toBe(false);
        fireEvent.click(screen.getByTestId('toggle'));
        expect(state()).toBe('true');
        expect(document.body.classList.contains(FULLSCREEN_VIEW_CLASS)).toBe(true);
        fireEvent.click(screen.getByTestId('toggle'));
        expect(document.body.classList.contains(FULLSCREEN_VIEW_CLASS)).toBe(false);
        fireEvent.click(screen.getByTestId('toggle'));
        unmount();
        expect(document.body.classList.contains(FULLSCREEN_VIEW_CLASS)).toBe(false);
    });

    it('Escape exits when nothing else owns the key', () => {
        render(<Probe />);
        fireEvent.click(screen.getByTestId('toggle'));
        fireEvent.keyDown(document.body, { key: 'Escape' });
        expect(state()).toBe('false');
    });

    it('Escape inside a text field or under an open modal does not exit', () => {
        render(<Probe />);
        fireEvent.click(screen.getByTestId('toggle'));
        fireEvent.keyDown(screen.getByTestId('field'), { key: 'Escape' });
        expect(state()).toBe('true');

        const modal = document.createElement('div');
        modal.className = 'ant-modal-wrap';
        document.body.appendChild(modal);
        fireEvent.keyDown(document.body, { key: 'Escape' });
        expect(state()).toBe('true');

        // The guard is what held it: with the modal gone the same key exits.
        modal.remove();
        fireEvent.keyDown(document.body, { key: 'Escape' });
        expect(state()).toBe('false');
    });

    it('a closed (display: none) antd modal wrap does not claim Escape', () => {
        const modal = document.createElement('div');
        modal.className = 'ant-modal-wrap';
        modal.setAttribute('style', 'display: none;');
        document.body.appendChild(modal);
        const e = new KeyboardEvent('keydown', { key: 'Escape' });
        Object.defineProperty(e, 'target', { value: document.body });
        expect(escapeIsClaimed(e)).toBe(false);
    });

    it('asks for native fullscreen, and leaving it (browser Esc) ends the view', () => {
        const request = jest.fn(() => Promise.resolve());
        (document.documentElement as any).requestFullscreen = request;
        render(<Probe />);
        fireEvent.click(screen.getByTestId('toggle'));
        expect(request).toHaveBeenCalledTimes(1);

        setFullscreenElement(document.documentElement);
        act(() => { document.dispatchEvent(new Event('fullscreenchange')); });
        expect(state()).toBe('true'); // entering is not leaving

        setFullscreenElement(null);
        act(() => { document.dispatchEvent(new Event('fullscreenchange')); });
        expect(state()).toBe('false');
        expect(document.body.classList.contains(FULLSCREEN_VIEW_CLASS)).toBe(false);
    });

    it('exit leaves native fullscreen when it is held', () => {
        (document.documentElement as any).requestFullscreen = jest.fn(() => Promise.resolve());
        const exitFs = jest.fn(() => Promise.resolve());
        (document as any).exitFullscreen = exitFs;
        render(<Probe />);
        fireEvent.click(screen.getByTestId('toggle'));
        setFullscreenElement(document.documentElement);
        fireEvent.click(screen.getByTestId('exit'));
        expect(exitFs).toHaveBeenCalledTimes(1);
        expect(state()).toBe('false');
    });

    it('stays in the view when the browser refuses native fullscreen', async () => {
        (document.documentElement as any).requestFullscreen = jest.fn(() => Promise.reject(new Error('denied')));
        render(<Probe />);
        fireEvent.click(screen.getByTestId('toggle'));
        await act(async () => { await Promise.resolve(); });
        expect(state()).toBe('true');
        // A fullscreenchange that never reported entry must not end it.
        act(() => { document.dispatchEvent(new Event('fullscreenchange')); });
        expect(state()).toBe('true');
    });
});

describe('full-screen view stylesheet', () => {
    const css = read('styles/theme-tokens.css');
    /** [selector, declarations] for every rule scoped to the view class. */
    const rules: Array<[string, string]> = [];
    const re = /([^{}]+)\{([^{}]*)\}/g;
    let m: RegExpExecArray | null;
    while ((m = re.exec(css)) !== null) {
        for (const sel of m[1].split(',').map(s => s.trim())) {
            if (sel.includes(`body.${FULLSCREEN_VIEW_CLASS}`)) rules.push([sel, m[2]]);
        }
    }
    const declsFor = (cls: string) =>
        rules.filter(([sel]) => new RegExp(`\\.${cls}$`).test(sel)).map(([, d]) => d).join(';');

    it.each([
        'app-header', 'folder-tree-panel', 'panel-toggle', 'panel-resizer',
        'cgp-toggle', 'ziya-collapsed-strip', 'ziya-version-stamp',
    ])('hides .%s', cls => {
        expect(declsFor(cls)).toMatch(/display:\s*none/);
    });

    it('keeps the composer but un-pins it, and lets it follow the last message', () => {
        const dock = declsFor('ziya-composer-dock');
        expect(dock).toMatch(/position:\s*static/);
        expect(dock).not.toMatch(/display:\s*none/);
        expect(declsFor('ziya-conversation-flow')).toMatch(/flex:\s*0 0 auto/);
    });

    it('gives the chat pane the whole viewport', () => {
        const pane = declsFor('chat-container');
        expect(pane).toMatch(/left:\s*0/);
        expect(pane).toMatch(/width:\s*var\(--viewport-width\)/);
        expect(pane).toMatch(/height:\s*var\(--viewport-height\)/);
    });
});

describe('App.tsx wiring', () => {
    const app = read('components/App.tsx');
    it.each([
        'useFullscreenView(',
        'data-testid="fullscreen-view-enter"',
        'data-testid="fullscreen-view-exit"',
        'className="ziya-conversation-flow"',
        'className="ziya-version-stamp"',
    ])('contains %s', needle => {
        expect(app).toContain(needle);
    });

    it('the header and the full-screen corner render the same brand mark', () => {
        // One definition, two uses: the corner mark cannot drift from the header's.
        expect(app.split('{brandMark}').length - 1).toBe(2);
        expect(app).toContain('data-testid="fullscreen-view-brand"');
        // Theme-aware: the mark's gradients switch on isDarkMode.
        const def = app.slice(app.indexOf('const brandMark = ('), app.indexOf('const chatContainerContent'));
        expect(def).toContain('isDarkMode');
        expect(def).toContain('>ℤ</span>');
        expect(def).toContain('>iya</span>');
    });
});

describe('full-screen brand mark stylesheet', () => {
    const css = read('styles/theme-tokens.css').replace(/\/\*[\s\S]*?\*\//g, '');
    const decls = (selector: string): string => {
        const out: string[] = [];
        const re = /([^{}]+)\{([^{}]*)\}/g;
        let m: RegExpExecArray | null;
        while ((m = re.exec(css)) !== null) {
            if (m[1].split(',').map(s => s.trim()).includes(selector)) out.push(m[2]);
        }
        return out.join(';');
    };

    it('is a semi-transparent, click-through mark pinned top-left', () => {
        const d = decls('.ziya-fullscreen-brand');
        expect(d).toMatch(/position:\s*fixed/);
        expect(d).toMatch(/left:\s*\d+px/);
        expect(d).toMatch(/top:\s*\d+px/);
        expect(d).toMatch(/pointer-events:\s*none/);
        const op = /opacity:\s*([\d.]+)/.exec(d);
        expect(op).not.toBeNull();
        expect(Number(op![1])).toBeGreaterThan(0);
        expect(Number(op![1])).toBeLessThan(1);
        expect(d).not.toMatch(/display:\s*none/);
    });

    it('reserves room at the top of the pane so the first message is not under it', () => {
        const pane = decls('body.ziya-fullscreen-view .chat-container');
        expect(pane).toMatch(/padding-top:\s*\d+px/);
        // Without border-box the padding would push the pane past the viewport.
        expect(pane).toMatch(/box-sizing:\s*border-box/);
    });
});
