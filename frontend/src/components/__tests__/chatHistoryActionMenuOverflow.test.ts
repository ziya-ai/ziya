/**
 * The conversation row's action menu (the ⋮ Dropdown in MUIChatHistory)
 * must stay inside the viewport.  antd's corner placements (bottomRight)
 * only FLIP on overflow (getOverflowOptions sets adjustY but no shiftY), so
 * once the child-fold items ("Expand children", "Collapse children", ...)
 * made the menu taller than the space on either side of a mid-screen row,
 * it stayed below the row and ran off the bottom of the display.  The fix
 * enables shiftY and caps the menu at the viewport height.  Static, like
 * the other chatHistory wiring tests: rendering the virtualized tree needs
 * the full context stack.
 */
import * as fs from 'fs';
import * as path from 'path';

const SRC = fs.readFileSync(path.resolve(__dirname, '..', 'MUIChatHistory.tsx'), 'utf8');
const code = SRC.split('\n').filter(l => !l.trim().startsWith('//')).join('\n');

function slice(start: string, end: string): string {
  const s = code.indexOf(start);
  expect(s).toBeGreaterThan(-1);
  const e = code.indexOf(end, s);
  expect(e).toBeGreaterThan(s);
  return code.slice(s, e);
}

describe('conversation action menu stays on screen', () => {
  it('the row Dropdown renders AntActionMenu and shifts vertically on overflow, not just flips', () => {
    const dropdown = slice('<Dropdown\n                    dropdownRender={() => <AntActionMenu', '</Dropdown>');
    expect(dropdown).toContain('placement="bottomRight"');
    // The config the Dropdown receives must shift, not only flip.
    expect(dropdown).toMatch(/autoAdjustOverflow=\{\{\s*adjustY:\s*1,\s*shiftY:\s*true\s*\}/);
  });

  it('the menu, which carries the child-fold items, is capped at the viewport and scrolls', () => {
    const menu = slice('const AntActionMenu = (', '\nconst ');
    expect(menu).toContain("key: 'children-collapse'");
    expect(menu).toMatch(/<AntMenu items=\{items\} style=\{\{[^}]*maxHeight:\s*'calc\(100vh - 16px\)'[^}]*overflowY:\s*'auto'/);
  });
});
