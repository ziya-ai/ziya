/** Layout is exercised in a browser regression as well: jsdom cannot lay out
 * viewport units. These tests pin the actual rendered iframe's constraint and
 * the resize-message seam, not a separate sizing helper. */
import React from 'react';
import { render, screen, fireEvent } from '@testing-library/react';
import { HTMLMockupRenderer } from '../HTMLMockupRenderer';

jest.mock('../../context/ThemeContext', () => ({
    useTheme: () => ({ isDarkMode: false }),
}));

const markup = '<header style="height:60px">Header</header><main style="height:100vh">Page</main>';

it.each(['mockup', 'figure'] as const)('bounds the %s viewport without rewriting responsive CSS', variant => {
    const { container } = render(<HTMLMockupRenderer html={markup} variant={variant} />);
    const frame = screen.getByTitle('HTML Mockup Preview') as HTMLIFrameElement;
    const doc = new DOMParser().parseFromString(frame.srcdoc, 'text/html');
    expect(doc.querySelector('main')!.style.height).toBe('100vh');
    expect(frame.getAttribute('sandbox')).toBe('allow-scripts');
    // Use the existing pop-out ceiling, not an arbitrary pixel cap. A height
    // transition must not feed intermediate viewports back to ResizeObserver.
    expect(frame.style.maxHeight).toBe('80vh');
    expect(frame.style.transition).toBe('');
    const id = /var mid = "([^"]+)"/.exec(frame.srcdoc)![1];
    const resize = (height: number, mockupId = id) => fireEvent(window,
        new MessageEvent('message', { data: { type: 'resize', height, mockupId } }));
    resize(360);
    expect(frame.style.height).toBe('360px');
    resize(1800);
    expect(frame.style.height).toBe('1800px');
    expect(frame.style.maxHeight).toBe('80vh');
    resize(240);
    expect(frame.style.height).toBe('240px');
    resize(999, 'another-frame-fullscreen');
    expect(frame.style.height).toBe('240px');
    expect(container.querySelectorAll('iframe')).toHaveLength(1);
});

it('keeps the pop-out viewport independent of inline auto sizing', () => {
    render(<HTMLMockupRenderer html={markup} />);
    fireEvent.click(screen.getByLabelText('Pop-out'));
    const inline = screen.getByTitle('HTML Mockup Preview') as HTMLIFrameElement;
    const fullscreen = screen.getByTitle('HTML Mockup Fullscreen') as HTMLIFrameElement;
    expect(fullscreen.style.height).toBe('80vh');
    expect(fullscreen.getAttribute('sandbox')).toBe('allow-scripts');
    const id = /var mid = "([^"]+)"/.exec(fullscreen.srcdoc)![1];
    fireEvent(window, new MessageEvent('message', {
        data: { type: 'resize', height: 9999, mockupId: id },
    }));
    expect(inline.style.height).toBe('150px');
    expect(inline.style.maxHeight).toBe('80vh');
});
