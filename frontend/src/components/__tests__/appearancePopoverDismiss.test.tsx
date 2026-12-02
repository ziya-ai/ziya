/**
 * @jest-environment jsdom
 *
 * The Appearance popover closes on a press outside it.  Positive controls:
 * the button opens it, and a press inside the panel leaves it open.
 */
import React from 'react';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { AppearancePopover } from '../AppearancePopover';
import { ThemeProvider } from '../../context/ThemeContext';
import { _resetAppearanceForTests } from '../../utils/appearance';

beforeEach(() => {
    localStorage.clear();
    _resetAppearanceForTests();
    window.matchMedia = window.matchMedia || ((() => ({
        matches: false, addEventListener: () => {}, removeEventListener: () => {},
    })) as any);
    jest.useFakeTimers();
});
afterEach(() => { jest.useRealTimers(); });

const settle = () => act(() => { jest.advanceTimersByTime(1000); });

/** The panel is on screen: present and not inside a hidden popup. */
const panelShown = (): boolean => {
    const panel = screen.queryByTestId('appearance-panel');
    return !!panel && !panel.closest('.ant-popover-hidden');
};

function open() {
    render(
        <ThemeProvider>
            <AppearancePopover />
            <div data-testid="elsewhere">conversation</div>
        </ThemeProvider>,
    );
    fireEvent.click(screen.getByTestId('appearance-button'));
    settle();
    expect(panelShown()).toBe(true);
}

/** A real press: the browser sends pointerdown, mousedown, then click. */
function press(el: Element) {
    fireEvent.pointerDown(el);
    fireEvent.mouseDown(el);
    fireEvent.mouseUp(el);
    fireEvent.click(el);
    settle();
}

it('a press outside closes it', () => {
    open();
    press(screen.getByTestId('elsewhere'));
    expect(panelShown()).toBe(false);
});

it('a press inside the panel leaves it open', () => {
    open();
    press(screen.getByRole('button', { name: 'Georgia' }));
    expect(panelShown()).toBe(true);
    expect(document.documentElement.getAttribute('data-font')).toBe('georgia');
});

it('a press outside closes it after a setting was changed inside', () => {
    open();
    press(screen.getByRole('button', { name: 'Georgia' }));
    press(screen.getByTestId('elsewhere'));
    expect(panelShown()).toBe(false);
});

// A disabled control gets pointerdown but no mousedown or click (measured in
// Chromium on the composer's disabled send button), so antd's own
// mousedown-based dismissal never sees the press.
it('a press on a disabled control outside closes it', () => {
    open();
    const disabled = document.createElement('button');
    disabled.disabled = true;
    document.body.appendChild(disabled);
    try {
        fireEvent.pointerDown(disabled);
        settle();
        expect(panelShown()).toBe(false);
    } finally {
        disabled.remove();
    }
});

// A press inside an iframe (an html-mockup) sends this window no pointer
// event at all; the window loses focus instead.
it('focus leaving the window closes it', () => {
    open();
    fireEvent.blur(window);
    settle();
    expect(panelShown()).toBe(false);
});

it('Escape closes it wherever focus is', () => {
    open();
    fireEvent.keyDown(document.body, { key: 'Escape', code: 'Escape', keyCode: 27 });
    settle();
    expect(panelShown()).toBe(false);
});

it('pointerdown inside the panel alone does not close it', () => {
    open();
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Georgia' }));
    settle();
    expect(panelShown()).toBe(true);
});

it('the button still closes it', () => {
    open();
    press(screen.getByTestId('appearance-button'));
    expect(panelShown()).toBe(false);
});

it('a press outside closes it after the theme was switched inside', () => {
    open();
    press(screen.getByText('Dark'));
    expect(panelShown()).toBe(true);
    press(screen.getByTestId('elsewhere'));
    expect(panelShown()).toBe(false);
});
