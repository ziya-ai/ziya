/**
 * Composer action buttons: attach, add reference, microphone.
 *
 * Each is one click with a hover tooltip.  The attach button was briefly a
 * two-item Dropdown (commit 15a908ae); that put a menu between the click and
 * the file picker, so "Add reference" is now a button of its own.
 */
import * as fs from 'fs';
import * as path from 'path';

const SOURCE = fs.readFileSync(
  path.join(__dirname, '..', 'SendChatContainer.tsx'),
  'utf-8',
);

/** Slice between two markers, failing if either is absent. */
function section(start: string, end: string): string {
  const s = SOURCE.indexOf(start);
  expect(s).toBeGreaterThan(-1);
  const e = SOURCE.indexOf(end, s + start.length);
  expect(e).toBeGreaterThan(s);
  return SOURCE.slice(s, e);
}

describe('composer action tooltips', () => {
  const attach = () => section('{/* Attach: one click', '{/* Add reference:');
  const reference = () => section('{/* Add reference:', '<AddReferenceModal');
  const microphone = () => section('<AddReferenceModal', '{/* Stop button when streaming');
  const actions = () => section('{/* Attach: one click', '{/* Stop button when streaming');

  test('uses the Ant Design Tooltip, and no Dropdown', () => {
    const antd = /import \{([^}]*)\} from 'antd';/.exec(SOURCE)?.[1].split(',').map(s => s.trim()) ?? [];
    expect(antd).toEqual(expect.arrayContaining(['Button', 'Tooltip']));
    expect(antd).not.toContain('Dropdown');
    expect(actions()).not.toContain('<Dropdown');
  });

  test('attach opens the file picker in one click and says what it does', () => {
    const a = attach();
    expect(a).toContain("<Tooltip title={supportsVision ? 'Attach image or document' : 'Attach document'}>");
    expect(a).toContain('onClick={() => fileInputRef.current?.click()}');
    expect(a).toContain("aria-label={supportsVision ? 'Attach image or document' : 'Attach document'}");
    expect(a).not.toContain('setAddReferenceOpen');
  });

  test('add reference is its own button and opens the reference dialog', () => {
    const r = reference();
    expect(r.match(/<Tooltip/g)).toHaveLength(1);
    expect(r).toContain('onClick={() => setAddReferenceOpen(true)}');
    expect(r).toContain('aria-label="Add reference"');
    expect(r).toContain('disabled={!currentConversationId || !currentProject}');
    expect(r).not.toContain('fileInputRef');
  });

  test('the microphone has a styled tooltip for each state', () => {
    const mic = microphone();
    expect(mic.match(/<Tooltip/g)).toHaveLength(1);
    expect(mic).toContain("'Stop recording and transcribe'");
    expect(mic).toContain("'Record voice input locally'");
  });

  test('wraps each button so a disabled one keeps a hoverable tooltip', () => {
    expect(actions().match(/<Tooltip/g)).toHaveLength(3);
    expect(actions().match(/<span style=\{\{ display: 'inline-flex' \}\}>/g)).toHaveLength(3);
  });
});
