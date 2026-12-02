/**
 * Seams of the "Remove N auto-added" button.  The helpers are unit-tested in
 * utils/__tests__/autoAddedContext.test.ts; each hop below is a place where
 * a correct helper could be left uncalled.  Static, like the other wiring
 * tests: these components need the full context stack to render.
 */
import * as fs from 'fs';
import * as path from 'path';

const SRC = path.resolve(__dirname, '..', '..');
const read = (f: string) => fs.readFileSync(path.join(SRC, f), 'utf8');

function slice(src: string, start: string, end: string): string {
  const s = src.indexOf(start);
  expect(s).toBeGreaterThan(-1);
  const e = src.indexOf(end, s + start.length);
  expect(e).toBeGreaterThan(s);
  return src.slice(s, e);
}

describe('a file the backend adds is remembered as auto-added', () => {
  const ctx = read('context/FolderContext.tsx');
  const handler = slice(ctx, 'const handleContextSync = async', "window.addEventListener('syncContextFromBackend'");

  it('the sync handler records it, from the selection as it was before the add', () => {
    expect(handler).toMatch(/backendAutoAdded\(addedToApply, checkedKeysRef\.current, reason\)/);
    expect(handler.indexOf('backendAutoAdded(')).toBeLessThan(handler.indexOf('setCheckedKeys('));
  });

  it('into the same set and tab state the button reads', () => {
    expect(handler).toContain('setAutoAddedFiles(');
    expect(handler).toContain("setTabState('ZIYA_AUTO_ADDED_FILES'");
  });
});

describe('a background conversation\'s writes stay out of this tab\'s selection', () => {
  // The selection is per tab and is sent with every conversation's turns.
  // A spawned child's file_write, streamed through this tab, used to check
  // the file here, so each child's files reached every other conversation,
  // and the next spawn copied them into its children.
  const api = read('apis/chatApi.ts');

  it('the file_write sync is for the conversation on screen', () => {
    const at = api.indexOf("reason: 'auto_context_write'");
    expect(at).toBeGreaterThan(-1);
    const gate = api.slice(api.lastIndexOf("unwrappedData.type === 'tool_display'", at), at);
    expect(gate).toContain("unwrappedData.tool_name === 'file_write'");
    expect(gate).toContain('isStreamingToCurrentConversation');
  });

  it('so are the model\'s context_add_file and context_remove_file', () => {
    // A removal by a background conversation used to uncheck the file for
    // the conversation on screen.  The server keeps the removal on the
    // background conversation's own record instead.
    const at = api.indexOf("reason: 'model_context_management'");
    expect(at).toBeGreaterThan(-1);
    const gate = api.slice(api.lastIndexOf("unwrappedData.type === 'tool_display'", at), at);
    expect(gate).toContain("unwrappedData.tool_name === 'context_remove_file'");
    expect(gate).toContain("unwrappedData.tool_name === 'context_add_file'");
    expect(gate).toContain('isStreamingToCurrentConversation');
  });

  it('so is the diff-validation context_sync', () => {
    expect(api).toMatch(/unwrappedData\.type === 'context_sync' && isStreamingToCurrentConversation/);
  });
});

describe('the button clears the conversation record, not only the tab', () => {
  const button = read('components/AutoAddedFilesButton.tsx');
  const explorer = read('components/MUIFileExplorer.tsx');

  it('the explorer renders it, and no longer its own copy', () => {
    expect(explorer).toContain('<AutoAddedFilesButton />');
    expect(explorer).not.toContain('removeAutoAddedFiles');
  });

  it('it reads the record of the conversation on screen', () => {
    expect(button).toMatch(/useActiveChat\(\)/);
    expect(button).toMatch(/fetchAutoContext\(projectId, conversationId\)/);
    // Re-read when the backend reports a file it added.
    expect(button).toMatch(/window\.addEventListener\('syncContextFromBackend', /);
    expect(button).toMatch(/window\.removeEventListener\('syncContextFromBackend', /);
  });

  it('it is shown for files only the record has', () => {
    expect(button).toMatch(/autoAddedSummary\(autoAddedFiles, serverFiles, /);
    expect(button).toMatch(/summary\.paths\.length === 0\) return null/);
  });

  it('a click clears both', () => {
    const click = slice(button, 'const onClick = async', 'return (');
    expect(click).toContain('removeAutoAddedFiles()');
    expect(click).toMatch(/clearAutoContext\(projectId, conversationId\)/);
    // Server-listed files that are checked here are unchecked too.
    expect(click).toContain('setCheckedKeys(');
  });

  it('"Remove all files" sits at the end of the file scroll', () => {
    expect(explorer).toMatch(/import \{[^}]*\bRemoveAllFilesButton\b[^}]*\} from '\.\/AutoAddedFilesButton'/);
    const scroll = slice(explorer, "<Box sx={{ flexGrow: 1, overflow: 'auto', minHeight: 0 }}>", '{/* Add Path Dialog */}');
    expect(scroll).toContain('<RemoveAllFilesButton />');
    // After the rows, not above them.
    expect(scroll.indexOf('<RemoveAllFilesButton />')).toBeGreaterThan(scroll.lastIndexOf('<TreeNode '));
  });

  it('it is offered only for a selection that is not all auto-added', () => {
    const all = button.slice(button.indexOf('export const RemoveAllFilesButton'));
    expect(all.length).toBeGreaterThan(0);
    expect(all).toMatch(/userSelectedKeys\(checkedKeys, summary\.paths\)/);
    expect(all).toMatch(/userKeys\.length === 0\) return null/);
  });

  it('its click clears the selection, the tab list and the record', () => {
    const all = button.slice(button.indexOf('export const RemoveAllFilesButton'));
    const click = slice(all, 'const onRemoveAll = async', 'return (');
    expect(click).toContain('removeAutoAddedFiles()');
    expect(click).toContain('setCheckedKeys([])');
    expect(click).toMatch(/clearAutoContext\(projectId, conversationId\)/);
  });

  it('its label counts files, with checked folders expanded', () => {
    const all = button.slice(button.indexOf('export const RemoveAllFilesButton'));
    // The same expansion the footer's estimate uses, then the auto-added.
    expect(all).toMatch(/allContextFiles\(\s*expandCheckedKeysToFiles\(checkedKeys\.map\(String\), folders as any\),\s*summary\.paths,/);
    expect(all).toContain('const count = files.length');
    expect(all).toContain('Remove all {count} {noun}');
  });

  it('the click asks first; only the confirmation removes', () => {
    const all = button.slice(button.indexOf('export const RemoveAllFilesButton'));
    expect(all).toContain('onClick={confirmRemoveAll}');
    expect(all).not.toMatch(/onClick=\{[^}]*onRemoveAll\(/);
    const confirm = slice(all, 'const confirmRemoveAll = ', 'if (userKeys.length === 0)');
    expect(confirm).toContain('Modal.confirm({');
    expect(confirm).toMatch(/onOk: \(\) => onRemoveAll\(\)/);
    // The popup states the same count as the button.
    expect(confirm).toContain('`Remove all ${count} ${noun} from context?`');
    // onRemoveAll has no other caller.
    expect(all.split('onRemoveAll(').length - 1).toBe(1);
  });

  it('a clear by either button is re-read by the other', () => {
    // Each button holds its own copy of the record's list.
    expect(button).toMatch(/window\.addEventListener\(AUTO_CONTEXT_CHANGED, /);
    expect(button).toMatch(/window\.removeEventListener\(AUTO_CONTEXT_CHANGED, /);
    expect(button.split('window.dispatchEvent(new Event(AUTO_CONTEXT_CHANGED))').length - 1).toBe(2);
  });

  it('client and server agree on the path', () => {
    const py = fs.readFileSync(path.resolve(SRC, '..', '..', 'app', 'api', 'chats.py'), 'utf8');
    const route = '/api/v1/projects/{project_id}/chats/{chat_id}/auto-context';
    expect(py).toContain(`@router.get("${route}")`);
    expect(py).toContain(`@router.delete("${route}")`);
    expect(read('utils/autoAddedContext.ts')).toMatch(/\/chats\/\$\{encodeURIComponent\(conversationId\)\}\/auto-context/);
  });
});
