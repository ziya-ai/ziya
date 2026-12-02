/**
 * @jest-environment jsdom
 *
 * Full-screen view: the side panel as a drawer over the conversation, plus
 * the keys that work without it (Cmd/Ctrl+←/→ between conversations,
 * Cmd/Ctrl+T for a new one).
 *
 * Seams under test:
 *  - drawer hook -> <body> class; leaving the view closes the drawer
 *  - body class -> the hidden panel is shown, floating, at the saved width
 *  - App.tsx -> hook, arrow, backdrop, un-collapsed FolderTree, key handlers
 *  - App.tsx key -> window event -> MUIChatHistory, which owns the order
 *  - FolderTree mounts the Chats tab even when it was never opened
 */
import React from 'react';
import * as fs from 'fs';
import * as path from 'path';
import { render, screen, fireEvent } from '@testing-library/react';
import {
    useFullscreenDrawer, FULLSCREEN_DRAWER_CLASS, FULLSCREEN_VIEW_CLASS,
} from '../../hooks/useFullscreenView';
import { CONVERSATION_STEP_EVENT, dispatchConversationStep } from '../../utils/conversationStep';

const read = (rel: string) => fs.readFileSync(path.join(__dirname, '..', '..', rel), 'utf8');

const Probe: React.FC<{ active: boolean }> = ({ active }) => {
    const d = useFullscreenDrawer(active);
    return (
        <>
            <button data-testid="toggle" onClick={d.toggle} />
            <button data-testid="hide" onClick={d.hide} />
            <span data-testid="open">{String(d.open)}</span>
            <textarea data-testid="field" />
        </>
    );
};
const open = () => screen.getByTestId('open').textContent;
const hasClass = () => document.body.classList.contains(FULLSCREEN_DRAWER_CLASS);

describe('useFullscreenDrawer', () => {
    it('opens only in full-screen view and sets the body class', () => {
        const { rerender } = render(<Probe active={false} />);
        fireEvent.click(screen.getByTestId('toggle'));
        expect(open()).toBe('false');
        expect(hasClass()).toBe(false);

        rerender(<Probe active={true} />);
        // A toggle made outside the view does not carry into it.
        expect(open()).toBe('false');
        fireEvent.click(screen.getByTestId('toggle'));
        expect(open()).toBe('true');
        expect(hasClass()).toBe(true);
        fireEvent.click(screen.getByTestId('hide'));
        expect(hasClass()).toBe(false);
    });

    it('leaving the view closes it, and re-entering starts closed', () => {
        const { rerender } = render(<Probe active={true} />);
        fireEvent.click(screen.getByTestId('toggle'));
        rerender(<Probe active={false} />);
        expect(hasClass()).toBe(false);
        rerender(<Probe active={true} />);
        expect(open()).toBe('false');
    });

    it('Escape closes the drawer and marks the key handled, so the view stays', () => {
        render(<Probe active={true} />);
        fireEvent.click(screen.getByTestId('toggle'));
        // fireEvent returns false when the event was default-prevented.
        expect(fireEvent.keyDown(document.body, { key: 'Escape' })).toBe(false);
        expect(open()).toBe('false');
        // Closed: the next Escape is left for the view's own handler.
        expect(fireEvent.keyDown(document.body, { key: 'Escape' })).toBe(true);
    });

    it('Escape in a text field is left alone', () => {
        render(<Probe active={true} />);
        fireEvent.click(screen.getByTestId('toggle'));
        fireEvent.keyDown(screen.getByTestId('field'), { key: 'Escape' });
        expect(open()).toBe('true');
    });
});

// Declarations of every rule in theme-tokens.css whose selector list names
// `selector` exactly.
const tokensCss = read('styles/theme-tokens.css').replace(/\/\*[\s\S]*?\*\//g, '');
const decls = (selector: string): string => {
    const out: string[] = [];
    const re = /([^{}]+)\{([^{}]*)\}/g;
    let m: RegExpExecArray | null;
    while ((m = re.exec(tokensCss)) !== null) {
        if (m[1].split(',').map(s => s.trim()).includes(selector)) out.push(m[2]);
    }
    return out.join(';');
};

describe('drawer stylesheet', () => {

    it('the panel is hidden in the view only while the drawer is closed', () => {
        const hidden = `body.${FULLSCREEN_VIEW_CLASS}:not(.${FULLSCREEN_DRAWER_CLASS}) .folder-tree-panel`;
        expect(decls(hidden)).toMatch(/display:\s*none/);
        // The unconditional rule is gone; it would hide the open drawer too.
        expect(decls(`body.${FULLSCREEN_VIEW_CLASS} .folder-tree-panel`)).toBe('');
    });

    it('the open drawer floats above the conversation at the saved panel width', () => {
        expect(decls(`body.${FULLSCREEN_DRAWER_CLASS}`)).toMatch(/--folder-panel-width:\s*var\(--z-drawer-width/);
        const panel = decls(`body.${FULLSCREEN_DRAWER_CLASS} .folder-tree-panel`);
        expect(panel).toMatch(/z-index:\s*1002/);
        expect(panel).toMatch(/box-shadow:/);
        // The conversation is not moved: the pane keeps left 0 / full width.
        const pane = decls(`body.${FULLSCREEN_VIEW_CLASS} .chat-container`);
        expect(pane).toMatch(/left:\s*0/);
        expect(pane).toMatch(/width:\s*var\(--viewport-width\)/);
    });

    it('the arrow hugs the left edge, and rides the panel edge when open', () => {
        const arrow = decls('.ziya-fullscreen-panel-arrow');
        expect(arrow).toMatch(/position:\s*fixed/);
        expect(arrow).toMatch(/left:\s*2px/);
        expect(arrow).toMatch(/top:\s*50%/);
        expect(decls('.ziya-fullscreen-panel-arrow.open')).toMatch(/left:\s*calc\(var\(--z-drawer-width/);
    });

    it('the brand mark is 50% opaque, 22px, and above the drawer', () => {
        const brand = decls('.ziya-fullscreen-brand');
        expect(brand).toMatch(/opacity:\s*0\.5\b/);
        expect(brand).toMatch(/font-size:\s*22px/);
        expect(brand).toMatch(/z-index:\s*1003/);
    });
});

describe('wiring', () => {
    const app = read('components/App.tsx');
    const history = read('components/MUIChatHistory.tsx');
    const tree = read('components/FolderTree.tsx');

    it.each([
        'useFullscreenDrawer(fullscreenView.active)',
        'data-testid="fullscreen-panel-arrow"',
        'data-testid="fullscreen-drawer-backdrop"',
        'isPanelCollapsed={isPanelCollapsed && !fullscreenDrawer.open}',
        "'--z-drawer-width'",
        "e.key === 'B'",
    ])('App.tsx contains %s', needle => {
        expect(app).toContain(needle);
    });

    it('the backdrop shares the panel\'s stacking context, so it cannot cover the panel', () => {
        // .container is position: fixed, hence a stacking context: the
        // panel's z-index 1002 only counts against siblings inside it.  With
        // the backdrop outside (z 1000 at the root) it sat above the panel
        // and took every click and wheel event.
        const css = read('index.css');
        const container = css.slice(css.indexOf('\n.container {'), css.indexOf('\n.container.panel-collapsed'));
        expect(container).toMatch(/position:\s*fixed/);          // the premise
        const open = app.indexOf('<div className={`container ');
        const panel = app.indexOf('<FolderTree isPanelCollapsed=');
        const backdrop = app.indexOf('data-testid="fullscreen-drawer-backdrop"');
        expect(open).toBeGreaterThan(-1);
        expect(panel).toBeGreaterThan(open);
        expect(backdrop).toBeGreaterThan(open);
        expect(backdrop).toBeLessThan(panel);
        // Inside it, the backdrop is below the panel.
        const z = (sel: string) => Number(/z-index:\s*(\d+)/.exec(decls(sel))?.[1]);
        expect(z('.ziya-fullscreen-drawer-backdrop')).toBeLessThan(
            z(`body.${FULLSCREEN_DRAWER_CLASS} .folder-tree-panel`));
    });

    it('choosing a conversation leaves the drawer open', () => {
        // The drawer is closed by the arrow, the backdrop and Escape only.
        // An effect on currentConversationId used to call hide(), so the
        // panel vanished on the click that picked a chat.
        expect(app).toContain('onClick={fullscreenDrawer.hide}');   // backdrop still closes it
        expect(app).toContain('onClick={fullscreenDrawer.toggle}'); // and the arrow
        // Nothing calls hide() itself, and no dependency list carries it.
        expect(app).not.toMatch(/fullscreenDrawer\.hide\(\)/);
        expect(app).not.toMatch(/\[[^\]]*fullscreenDrawer\.hide[^\]]*\]/);
    });

    it('Cmd/Ctrl+T is taken only in full-screen view', () => {
        expect(app).toMatch(/fullscreenView\.active && isNewConversationKey\(e, /);
        // The handler must be rebuilt when the view changes, or it reads a stale flag.
        const deps = app.slice(app.indexOf('window.addEventListener(\'keydown\', handleKeyDown)'));
        expect(deps.slice(0, deps.indexOf(']);'))).toContain('fullscreenView.active');
    });

    it('the step key is not gated on the view and yields to a field holding text', () => {
        const at = app.indexOf('conversationStepKey(e, ');
        expect(at).toBeGreaterThan(-1);
        const use = app.slice(at, at + 400);
        expect(use).toContain('typingInProgress(e.target)');
        expect(use).toContain('dispatchConversationStep(');
        expect(use).not.toContain('fullscreenView.active');
    });

    it('MUIChatHistory answers the step event from its own row order', () => {
        expect(history).toMatch(/window\.addEventListener\(CONVERSATION_STEP_EVENT, /);
        expect(history).toMatch(/window\.removeEventListener\(CONVERSATION_STEP_EVENT, /);
        const at = history.indexOf('stepConversationId(');
        expect(at).toBeGreaterThan(-1);
        const use = history.slice(at - 300, at + 300);
        expect(use).toContain('listedConversationIds(');
        expect(use).toContain('allConversationIds(');
        expect(use).toContain('loadConversation(');
    });

    it('the Chats tab is mounted even if it was never opened', () => {
        const chats = tree.slice(tree.indexOf("key: '3'"), tree.indexOf('<MUIChatHistory />'));
        expect(chats).toContain('forceRender: true');
    });

    it('the event name is shared, not retyped', () => {
        expect(CONVERSATION_STEP_EVENT).toBe('ziya:conversation-step');
        const seen: number[] = [];
        const on = (e: Event) => seen.push((e as CustomEvent).detail.direction);
        window.addEventListener(CONVERSATION_STEP_EVENT, on);
        dispatchConversationStep(1);
        dispatchConversationStep(-1);
        window.removeEventListener(CONVERSATION_STEP_EVENT, on);
        expect(seen).toEqual([1, -1]);
    });
});
