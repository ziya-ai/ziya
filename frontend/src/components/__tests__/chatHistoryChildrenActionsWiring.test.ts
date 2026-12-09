/**
 * The sidebar row menu of a conversation with children offers Pause /
 * Resume / Stop children, the same operations as the composer's wait line
 * (2026-12-07).  Static, like the other chatHistory wiring tests: rendering
 * the virtualized tree needs the full context stack.
 */
import * as fs from 'fs';
import * as path from 'path';

const SRC = fs.readFileSync(path.resolve(__dirname, '..', 'MUIChatHistory.tsx'), 'utf8');
const menu = SRC.slice(SRC.indexOf('const AntActionMenu = ('), SRC.indexOf('// Re-anchor TaskPlan folders'));

describe('row menu: pause, resume and stop children', () => {
  it('the three items are in the child block, after the fold items', () => {
    const block = menu.slice(menu.indexOf('if (childSummary && onSetChildFold) {'), menu.indexOf("key: 'edit'"));
    const at = (key: string) => block.indexOf(`key: '${key}'`);
    expect(at('children-collapse')).toBeGreaterThan(-1);                    // control: the block
    for (const [key, action] of [['children-pause', 'pause'], ['children-resume', 'resume'],
      ['children-stop', 'stop']]) {
      expect(at(key)).toBeGreaterThan(at('children-collapse'));
      expect(block).toContain(`key: '${key}'`);
      expect(block).toContain(`treeAction(e, '${action}')`);
    }
  });

  it('each posts for the row, to the children scope, and reports the answer', () => {
    expect(menu).toContain("postTreeAction(nodeId, 'children', action)");
    expect(menu).toContain('message.success(r.message) : message.info(r.message)');
    expect(SRC).toContain("import { postTreeAction, stopChildrenQuestion } from '../utils/childTreeActions';");
  });

  it('Stop asks first, with the number of conversations under the row', () => {
    expect(menu).toMatch(
      /action === 'stop' && !window\.confirm\(stopChildrenQuestion\(childSummary\.total\)\)\) return;/);
  });
});
