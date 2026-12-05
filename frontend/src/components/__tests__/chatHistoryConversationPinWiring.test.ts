/**
 * Seam guard for sidebar pins.  Pins live on the server record
 * (Conversation.pinned, ConversationFolder.pinned); the ordering, filter
 * and merge rules are unit-tested in utils/__tests__/chatTreeConversationPin
 * .test.ts, chatPins.test.ts and syncMergePinned.test.ts.  This checks each
 * hop MUIChatHistory and the folder sync API add between them: the pinned
 * sets are derived from the records, toggling writes the record through
 * the shared mutation paths, the conversation menu offers the action, both
 * sort sites and the sort hash see the conversation set, the row shows the
 * pin, the recency filter exempts pinned ids, and the folder mapping
 * carries the flag in both directions.  Static, like the other wiring
 * tests, because rendering the virtualized tree needs the full context
 * stack.
 */
import * as fs from 'fs';
import * as path from 'path';

const read = (...p: string[]) => fs.readFileSync(path.resolve(__dirname, '..', ...p), 'utf8');
const SRC = read('MUIChatHistory.tsx');
const code = SRC.split('\n').filter(l => !l.trim().startsWith('//')).join('\n');

function slice(start: string, end: string): string {
  const s = code.indexOf(start);
  expect(s).toBeGreaterThan(-1);
  const e = code.indexOf(end, s);
  expect(e).toBeGreaterThan(s);
  return code.slice(s, e);
}

describe('sidebar pin wiring: conversations', () => {
  it('the pinned set is derived from the conversation records, with a stable identity', () => {
    const memo = slice('const pinnedConversations = useMemo(', 'const [newFolderDialogOpen');
    expect(memo).toContain('if (c.pinned) ids.push(c.id);');
    expect(memo).toContain('stableIdSet(pinnedConversationsRef.current, ids)');
    expect(memo).toContain('}, [conversations]);');
    // Not browser storage: that is what made pins per-browser.
    expect(code).not.toContain('ZIYA_PINNED_CONVERSATIONS');
  });

  it('toggling writes the record through mutateConversationMeta and updates state functionally', () => {
    const toggle = slice('const togglePinConversation = async (nodeId: string) => {', 'const togglePin = (id: string) => {');
    expect(toggle).toContain('{ pinned: next }');
    expect(toggle).toContain('mutateConversationMeta(');
    expect(toggle).toContain('setConversations(prev => prev.map(c =>');
    expect(toggle).toContain('_version: result.conversation?._version');
  });

  it('the row handler routes conv- ids to conversations and everything else to folders', () => {
    const route = slice('const togglePin = (id: string) => {', 'const handleEdit = (id: string) => {');
    expect(route).toContain("if (id.startsWith('conv-')) void togglePinConversation(id);");
    expect(route).toContain('else void togglePinFolder(id);');
    expect(code).toContain('onPin={togglePin}');
    expect(code).not.toContain('onPin={togglePinFolder}');
  });

  it('the conversation menu offers Pin to Top / Unpin, as the folder menu does', () => {
    const convMenu = slice("{ key: 'edit', label: 'Rename'", '} else { // isFolder');
    expect(convMenu).toContain("key: 'pin', label: isPinned ? 'Unpin' : 'Pin to Top'");
    expect(convMenu).toContain('handleAntAction(onPin, e.domEvent)');
    const folderMenu = slice('} else { // isFolder', 'return <AntMenu items={items}');
    expect(folderMenu).toContain("key: 'pin', label: isPinned ? 'Unpin' : 'Pin to Top'");
  });

  it('both sort sites pass the pinned set and the sort hash and memo notice it changing', () => {
    const calls = code.match(/sortComparator\(a, b, taskPlanBoost, activeConvIds, pinnedConversations\)/g) || [];
    expect(calls).toHaveLength(2);
    expect(code).not.toContain('sortComparator(a, b, taskPlanBoost, activeConvIds))');
    const sortHash = slice('const oh = fnv1a();', 'const sortHash = oh.value();');
    expect(sortHash).toContain("pinnedConversations.forEach(id => oh.add('pinconv:' + id));");
    expect(code).toMatch(/\[conversations, folders, pinnedFolders, pinnedConversations, /);
  });

  it('a pinned conversation row gets isPinned', () => {
    expect(code).toContain("? pinnedFolders.has(nodeId)\n                  : nodeId.startsWith('conv-') && pinnedConversations.has(nodeId.substring(5));");
  });

  it('the recency filter exempts pinned conversations and recomputes when the set changes', () => {
    const exempt = slice('const recencyExempt = useMemo(', 'const recencyFiltered = useMemo(');
    expect(exempt).toContain('pinnedConversations.forEach(id => s.add(id));');
    // The exemption is dropped while the sidebar's Pinned filter is ticked
    // (chatHistoryFlagFilterWiring.test.ts), so that tick is a dependency too.
    expect(exempt).toContain('if (!flagFilter.pinned) pinnedConversations.forEach(id => s.add(id));');
    expect(exempt).toMatch(/\[currentConversationId, streamingConversations, runningTaskConversations, pinnedConversations, flagFilter\.pinned\]/);
  });
});

describe('sidebar pin wiring: folders', () => {
  it('the pinned set is the folder records plus not-yet-migrated browser pins', () => {
    const memo = slice('const pinnedFolders = useMemo(', 'const pinnedConversationsRef');
    expect(memo).toContain('new Set(legacyPinnedFolders)');
    expect(memo).toContain('if (f.pinned) ids.add(f.id);');
    expect(memo).toContain('stableIdSet(pinnedFoldersRef.current, ids)');
  });

  it('toggling writes the folder record through updateFolder', () => {
    const toggle = slice('const togglePinFolder = async (folderId: string) => {', 'const togglePinConversation = async');
    expect(toggle).toContain('await updateFolder({ ...folder, pinned: next });');
    // Unpinning must also drop a browser-local pin, or the row stays pinned.
    expect(toggle).toContain('setLegacyPinnedFolders(');
  });

  it('browser-local pins are moved onto the record and then dropped from localStorage', () => {
    const migrate = slice('const migratingPinsRef = useRef', 'const createDragGhost = useCallback(');
    expect(migrate).toContain('await updateFolder({ ...f, pinned: true });');
    expect(migrate).toContain('done.forEach(id => next.delete(id));');
    expect(code).toContain("localStorage.setItem('ZIYA_PINNED_FOLDERS', JSON.stringify([...legacyPinnedFolders]));");
  });

  it('the folder sync mapping carries pinned from the server in both mappers', () => {
    const api = read('..', 'api', 'folderSyncApi.ts');
    expect(api.match(/pinned: g\.pinned === true,/g) || []).toHaveLength(2);
    // Outbound: folders are sent whole, so the field rides along.
    expect(api).toContain('body: JSON.stringify({ groups: folders })');
  });
});
