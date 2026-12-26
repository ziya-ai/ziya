/**
 * @jest-environment jsdom
 *
 * The file selection belongs to the conversation (utils/conversationSelection.ts,
 * design/context-scopes.md step 4).  Before, the tab's checked files were
 * sent with every conversation the tab submitted.
 *
 * Seams under test:
 *  - what a send carries (requestSelection) for a bound conversation, an
 *    unbound one, a paused tab and a window overlay;
 *  - what the tree shows on switching conversation (shownFor / carriedSelection);
 *  - the overlay surviving in tab storage;
 *  - the three call sites: chatApi's payload, the provider mount, the chip.
 */
import * as fs from 'fs';
import * as path from 'path';
import {
    bindSelection, boundSelection, carriedSelection, diffOverlay, endOverlay, getOverlay,
    rememberOverlayChecked, requestSelection, resetSelectionStateForTests, sameSet,
    selectionVersion, setSelectionPaused, setSynced, shownFor, startOverlay,
    subscribeSelection, syncedSelection,
    beginScopeEdit, currentScope, editScopeNow, NO_SCOPES, scopeOrigins, setEditScope,
    setScopeInfo, takeTabRequest, requestTabAfterLoad, turnFiles,
} from '../conversationSelection';

const read = (rel: string) => fs.readFileSync(path.join(__dirname, '..', '..', rel), 'utf8');

beforeEach(() => resetSelectionStateForTests());

describe('what a send carries', () => {
    it('nothing for a conversation this tab is not showing', () => {
        bindSelection('A', ['a.py']);
        expect(requestSelection('B', ['a.py'])).toBeNull();
        // Control: the bound conversation does carry it.
        expect(requestSelection('A', ['a.py'])).not.toBeNull();
    });

    it('the checked files, and what was unchecked since the server last knew', () => {
        bindSelection('A', ['a.py', 'b.py', 'c.py']);
        expect(requestSelection('A', ['a.py', 'new.py'])).toEqual({
            conversation_id: 'A', files: ['a.py', 'new.py'], removed: ['b.py', 'c.py'],
        });
        // Until the server is told, a second send repeats the removal.
        expect(requestSelection('A', ['a.py', 'new.py'])!.removed).toEqual(['b.py', 'c.py']);
        setSynced(['a.py', 'new.py']);
        expect(requestSelection('A', ['a.py', 'new.py'])!.removed).toEqual([]);
        expect(syncedSelection()).toEqual(['a.py', 'new.py']);
    });

    it('nothing while the tab is switching project', () => {
        bindSelection('A', ['a.py']);
        setSelectionPaused(true);
        // The tree is cleared during a switch; sent as-is it would read as
        // the user unchecking every file of the old conversation.
        expect(requestSelection('A', [])).toBeNull();
        setSelectionPaused(false);
        expect(requestSelection('A', [])).toEqual({ conversation_id: 'A', files: [], removed: ['a.py'] });
    });

    it('under an overlay: the base as the selection, the difference for this turn only', () => {
        bindSelection('A', ['a.py', 'b.py']);
        startOverlay('A', ['a.py', 'b.py']);
        const out = requestSelection('A', ['a.py', 'try.py'])!;
        expect(out).toEqual({
            conversation_id: 'A', files: ['a.py', 'b.py'],
            overlay: { add: ['try.py'], remove: ['b.py'] },
        });
        expect(out.removed).toBeUndefined();
    });
});

describe('the window overlay', () => {
    it('is per conversation, survives a reload of the module state, and ends', () => {
        startOverlay('A', ['a.py']);
        rememberOverlayChecked('A', ['a.py', 'x.py']);
        expect(getOverlay('A')).toEqual({ base: ['a.py'], checked: ['a.py', 'x.py'] });
        expect(getOverlay('B')).toBeNull();
        expect(JSON.parse(sessionStorage.getItem('ZIYA_CONTEXT_OVERLAYS')!).A.checked).toEqual(['a.py', 'x.py']);
        endOverlay('A');
        expect(getOverlay('A')).toBeNull();
        expect(sessionStorage.getItem('ZIYA_CONTEXT_OVERLAYS')).toBe('{}');
        // Remembering for a conversation with no overlay starts none.
        rememberOverlayChecked('B', ['b.py']);
        expect(getOverlay('B')).toBeNull();
    });

    it('subscribers hear binds, overlay starts and ends', () => {
        let n = 0;
        const off = subscribeSelection(() => { n += 1; });
        const v = selectionVersion();
        bindSelection('A', []);
        startOverlay('A', []);
        endOverlay('A');
        expect(n).toBe(3);
        expect(selectionVersion()).toBe(v + 3);
        off();
        bindSelection(null);
        expect(n).toBe(3);
        expect(boundSelection()).toBeNull();
    });

    it('diffOverlay', () => {
        expect(diffOverlay(['a', 'b'], ['b', 'c'])).toEqual({ add: ['c'], remove: ['a'] });
        expect(diffOverlay(['a'], ['a'])).toEqual({ add: [], remove: [] });
    });
});

describe('what the tree shows on switching conversation', () => {
    const view = (selection: string[] | null, record: [string, string][]) => ({
        selection,
        record: record.map(([p, owner]) => ({ path: p, owner })),
        shown: [...(selection ?? []), ...record.map(([p]) => p).filter(p => !(selection ?? []).includes(p))],
        scopes: NO_SCOPES,
        excluded: [] as string[],
    });

    it('a conversation with a stored selection shows its own files, not the tab\'s', () => {
        expect(shownFor(view(['mine.py'], [['inh.py', 'inherited']]), ['tab.py'])).toEqual(['mine.py', 'inh.py']);
        // Stored and empty is still its own.
        expect(shownFor(view([], []), ['tab.py'])).toEqual([]);
    });

    it('a conversation with none keeps the tab\'s files and adds what its record holds', () => {
        expect(shownFor(view(null, [['auto.py', 'auto']]), ['tab.py'])).toEqual(['tab.py', 'auto.py']);
        // No record at all (a conversation not saved yet).
        expect(shownFor(null, ['tab.py'])).toEqual(['tab.py']);
    });

    it('what is carried over leaves the previous conversation\'s system files behind', () => {
        expect(carriedSelection(['u.py', 'auto.py', 'inh.py'], ['auto.py', 'inh.py'])).toEqual(['u.py']);
    });

    it('sameSet ignores order and repeats', () => {
        expect(sameSet(['a', 'b'], ['b', 'a', 'a'])).toBe(true);
        expect(sameSet(['a'], ['a', 'b'])).toBe(false);
    });
});

describe('wiring', () => {
    it('chatApi puts the selection on the turn, and not on a background turn', () => {
        const api = read('apis/chatApi.ts');
        expect(api).toContain("import { requestSelection, turnFiles } from '../utils/conversationSelection';");
        expect(api).toMatch(/const selection = background \? null : requestSelection\(conversationId, checkedItems\);/);
        const payload = api.slice(api.indexOf('const payload = {'));
        expect(payload.slice(0, payload.indexOf('};'))).toContain('...(selection ? { selection } : {})');
    });

    it('the sync is mounted inside the folder provider', () => {
        const providers = read('components/AppProviders.tsx');
        const open = providers.indexOf('<FolderProvider>');
        const close = providers.indexOf('</FolderProvider>');
        const at = providers.indexOf('<ConversationSelectionSync />');
        expect(open).toBeGreaterThan(-1);
        expect(at).toBeGreaterThan(open);
        expect(at).toBeLessThan(close);
    });

    it('the scope menu is in the file explorer, not the context bar', () => {
        expect(read('components/ActiveContextBar.tsx')).not.toContain('ContextOverlayChip');
        const explorer = read('components/MUIFileExplorer.tsx');
        expect(explorer).toContain('<FileScopeMenu />');
        expect(explorer).toContain('const scopeOrigins = useScopeOrigins();');
        expect(explorer).toContain('scopeOrigins[String(node.key)]');
    });

    it('a turn sent while a folder or project list is in the tree carries the conversation\'s files', () => {
        expect(read('apis/chatApi.ts')).toContain('files: turnFiles(conversationId, checkedItems),');
    });

    it('the sync loads and saves the list of the scope being edited', () => {
        const sync = read('components/ConversationSelectionSync.tsx');
        expect(sync).toContain('beginScopeEdit(own, list)');
        expect(sync).toContain('saveScopeFiles(projectId, cid, edited, cur)');
        // The conversation's own selection is not saved from a folder's list.
        expect(sync).toContain("editScopeNow() !== 'conversation'");
    });

    it('the sync loads on conversation change and saves only what the user changed', () => {
        const sync = read('components/ConversationSelectionSync.tsx');
        expect(sync).toContain('fetchSelection(projectId, cid)');
        expect(sync).toContain('shownFor(view, carried)');
        expect(sync).toContain('saveSelection(projectId, cid, cur, removed)');
        // Bound only after the load, so a send during it is not taken as
        // this conversation's selection.
        expect(sync.indexOf('bindSelection(null)')).toBeLessThan(sync.indexOf('bindSelection(cid, '));
    });
});

describe('scopes: Tab, Conversation, Folder, Project', () => {
    const scopes = { project: ['base.py'], folder: ['f.md', 'up.md'], folderOwn: ['f.md'], folderId: 'g1', folderName: 'Handoff' };

    it('the scope is Conversation unless the tab has changes of its own', () => {
        bindSelection('A', ['a.py']);
        expect(currentScope('A')).toBe('conversation');
        startOverlay('A', ['a.py']);
        expect(currentScope('A')).toBe('tab');
        expect(currentScope('B')).toBe('conversation');
    });

    it('while a folder list is in the tree, a send carries the conversation\'s own files', () => {
        bindSelection('A', ['mine.py', 'f.md']);
        // Control: at Conversation the tree is what is sent.
        expect(turnFiles('A', ['mine.py', 'f.md'])).toEqual(['mine.py', 'f.md']);
        setEditScope('folder');
        beginScopeEdit(['mine.py'], ['f.md']);
        expect(editScopeNow()).toBe('folder');
        expect(turnFiles('A', ['f.md', 'new-folder-file.md'])).toEqual(['mine.py']);
        expect(requestSelection('A', ['f.md', 'new-folder-file.md'])).toEqual({
            conversation_id: 'A', files: ['mine.py'], removed: [],
        });
        // Another conversation's send from this tab is untouched.
        expect(turnFiles('B', ['x.py'])).toEqual(['x.py']);
    });

    it('badges: where a checked file comes from, at Conversation and Tab only', () => {
        bindSelection('A', []);
        setScopeInfo(scopes);
        expect(scopeOrigins('A', ['base.py', 'f.md', 'up.md', 'mine.py'])).toEqual({
            'base.py': 'project', 'f.md': 'folder', 'up.md': 'folder',
        });
        startOverlay('A', ['base.py']);
        expect(scopeOrigins('A', ['base.py', 'scratch.md'])['scratch.md']).toBe('tab');
        endOverlay('A');
        setEditScope('project');
        expect(scopeOrigins('A', ['base.py'])).toEqual({});
        expect(scopeOrigins('B', ['base.py'])).toEqual({});
    });

    it('a new conversation in a folder with files starts from them, not from the tab', () => {
        const v = { selection: null, record: [], shown: [], scopes, excluded: ['up.md'] };
        expect(shownFor(v, ['tab.py'])).toEqual(['base.py', 'f.md']);
        // Control: a folder with no files keeps the tab's.
        const bare = { ...v, scopes: { ...scopes, folder: [], folderOwn: [] }, excluded: [] };
        expect(shownFor(bare, ['tab.py'])).toEqual(['tab.py', 'base.py']);
    });

    it('Tab asked for from a folder list waits for the conversation\'s files', () => {
        expect(takeTabRequest()).toBe(false);
        requestTabAfterLoad();
        expect(takeTabRequest()).toBe(true);
        expect(takeTabRequest()).toBe(false);
    });
});
