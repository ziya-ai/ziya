/**
 * The conversation list must not be able to grow a horizontal scrollbar.
 *
 * react-window's outer element is `overflow: auto` on both axes.  With
 * classic (always-visible) scrollbars, any content a few pixels wider than
 * the list made a horizontal scrollbar appear, which took ~14px off the
 * viewport height.  Parked at the bottom, the scroll position was then
 * re-clamped each time the bar came and went, and the list jittered up and
 * down continuously (measured: clientHeight 459 <-> 445, scrollWidth
 * 655 <-> 675 against a clientWidth of 655).  The list never scrolls
 * sideways, so the axis is closed on the list itself.
 *
 * Static, like the other MUIChatHistory wiring tests: rendering the
 * virtualized tree needs the full context stack.
 */
import * as fs from 'fs';
import * as path from 'path';

const SRC = fs.readFileSync(path.resolve(__dirname, '..', 'MUIChatHistory.tsx'), 'utf8');

describe('chat list horizontal overflow', () => {
  it('the virtual list closes the horizontal axis and keeps the vertical one', () => {
    // The JSX element, not the `useRef<FixedSizeList>` type argument.
    const start = SRC.search(/<FixedSizeList\s*\n/);
    expect(start).toBeGreaterThan(-1);
    const end = SRC.indexOf('itemData={{', start);
    expect(end).toBeGreaterThan(start);
    const props = SRC.slice(start, end);
    expect(props).toMatch(/style=\{\{[^}]*overflowX:\s*'hidden'/);
    // Vertical scrolling is react-window's own `overflow: auto`; it must not
    // be overridden here.
    expect(props).not.toMatch(/overflowY:|overflow:\s*'hidden'/);
  });

  it('the unfiled divider keeps its padding inside the row width', () => {
    // The source of the overflow: react-window gives the row width 100%, and
    // the divider's 12px + 8px padding was added on top of it.
    const start = SRC.indexOf('data-testid="unfiled-divider"');
    expect(start).toBeGreaterThan(-1);
    const end = SRC.indexOf('}}>', start);
    expect(end).toBeGreaterThan(start);
    const style = SRC.slice(start, end);
    expect(style).toContain('...rowStyle');
    expect(style).toMatch(/padding:\s*'0 8px 0 12px'/);
    expect(style).toMatch(/boxSizing:\s*'border-box'/);
  });
});
