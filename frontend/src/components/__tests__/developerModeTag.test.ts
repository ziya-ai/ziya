/**
 * Developer-mode indicator (design/developer-mode.md).
 *
 * The server reports `developerMode` on /api/config; the left-panel footer
 * shows a tag while it is on.  Static, like the other wiring tests: the
 * footer needs the full context stack to render.
 */
import * as fs from 'fs';
import * as path from 'path';

const SRC = path.resolve(__dirname, '..', '..');
const read = (f: string) => fs.readFileSync(path.join(SRC, f), 'utf8');

describe('developer mode indicator', () => {
  it('the config type carries the flag', () => {
    expect(read('types/config.ts')).toMatch(/developerMode\?: boolean;/);
  });

  it('the tag renders nothing unless the server says the mode is on', () => {
    const tag = read('components/DeveloperModeTag.tsx');
    expect(tag).toContain('useConfig()');
    expect(tag).toMatch(/if \(!config\.developerMode\) return null;/);
    expect(tag).toContain('data-testid="developer-mode-tag"');
  });

  it('the tag has no control: the mode is set at server start only', () => {
    expect(read('components/DeveloperModeTag.tsx')).not.toMatch(/onClick|onChange|fetch\(/);
  });

  it('the footer mounts it', () => {
    const tree = read('components/FolderTree.tsx');
    expect(tree).toMatch(/import \{ DeveloperModeTag \} from '\.\/DeveloperModeTag';/);
    expect(tree).toContain('<DeveloperModeTag />');
  });
});
