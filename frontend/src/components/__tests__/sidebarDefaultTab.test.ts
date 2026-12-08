/**
 * A browser with no stored sidebar tab opens on Chats, not Files.
 *
 * Seam under test: the fallback key FolderTree uses when ZIYA_ACTIVE_TAB is
 * absent must be the key of the tab that renders the chat list.  The tab is
 * located by the component it renders, so reordering or renumbering the
 * tabs cannot leave the default pointing at a different one.
 *
 * Static for the same reason as folderTreeSwitchBanner.test.ts: rendering
 * FolderTree needs five contexts mocked, and the content of the assertion is
 * "this constant is the fallback, and it names this tab".
 */

import * as fs from 'fs';
import * as path from 'path';

const TREE = fs.readFileSync(path.resolve(__dirname, '..', 'FolderTree.tsx'), 'utf8');

/** Key of the tab whose children render `<Component />`. */
const tabKeyOf = (component: string): string => {
  const at = TREE.indexOf(`<${component} />`);
  expect(at).toBeGreaterThan(-1);
  const keys = Array.from(TREE.slice(0, at).matchAll(/key:\s*'([^']+)'/g));
  expect(keys.length).toBeGreaterThan(0);
  return keys[keys.length - 1][1];
};

const defaultKey = (): string => {
  const m = /const\s+DEFAULT_TAB_KEY\s*=\s*'([^']+)'/.exec(TREE);
  expect(m).not.toBeNull();
  return m![1];
};

describe('sidebar default tab', () => {
  it('precondition: Files and Chats are different tabs', () => {
    expect(tabKeyOf('MUIFileExplorer')).not.toBe(tabKeyOf('MUIChatHistory'));
  });

  it('the default key is the Chats tab', () => {
    expect(defaultKey()).toBe(tabKeyOf('MUIChatHistory'));
    expect(defaultKey()).not.toBe(tabKeyOf('MUIFileExplorer'));
  });

  it('the initial tab is the stored one, else the default', () => {
    expect(TREE).toMatch(
      /useState\(\(\)\s*=>\s*localStorage\.getItem\(ACTIVE_TAB_KEY\)\s*\|\|\s*DEFAULT_TAB_KEY\)/);
  });

  it('no literal tab key is left as a fallback', () => {
    expect(TREE).not.toMatch(/getItem\(ACTIVE_TAB_KEY\)\s*\|\|\s*'/);
    expect(TREE).not.toMatch(/defaultActiveKey="/);
  });

  it('the Tabs component is given the same default', () => {
    expect(TREE).toMatch(/defaultActiveKey=\{DEFAULT_TAB_KEY\}/);
  });
});
