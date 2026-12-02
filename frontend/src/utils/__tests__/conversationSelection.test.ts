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
        expect(api).toContain("import { requestSelection } from '../utils/conversationSelection';");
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

    it('the context bar renders the overlay chip for the conversation on screen', () => {
        const bar = read('components/ActiveContextBar.tsx');
        expect(bar).toContain('<ContextOverlayChip conversationId={activeChat?.currentConversationId ?? null}');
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
