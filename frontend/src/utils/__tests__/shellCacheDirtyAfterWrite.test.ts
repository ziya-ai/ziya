/**
 * The shell cache must be marked dirty AFTER a write commits, not only before.
 *
 * getConversationShells keeps a Map<id, shell> and re-reads only the ids in
 * shellCacheDirtyIds.  Every mutator marked its ids dirty on entry, before
 * its IndexedDB transaction had run.  A getConversationShells call landing
 * between the mark and the commit cleared the mark, re-read the PRE-write
 * record, and cached it; nothing marked the id again, so the cache served
 * the old record until the 60 s TTL.  For a conversation moved to another
 * project that is its old projectId: the project-switch preload and the
 * server sync both filter shells by projectId.
 *
 * The full-rebuild path had the same hole from the other side: it cleared
 * the whole dirty set after its cursor scan, including ids marked while the
 * scan was running.
 *
 * Source-level: there is no IndexedDB in this test environment.  Each
 * assertion is scoped to the method it is about.
 * DIRECTION: against the old db.ts there is no withShellsDirty, the delete
 * and folder-move handlers resolve without marking, and the rebuild calls
 * shellCacheDirtyIds.clear().
 */
import * as fs from 'fs';
import * as path from 'path';

const src = fs.readFileSync(path.join(__dirname, '..', 'db.ts'), 'utf8');

function method(startMarker: string, endMarker: string): string {
    const start = src.indexOf(startMarker);
    expect(start).toBeGreaterThan(-1);
    const end = src.indexOf(endMarker, start + startMarker.length);
    expect(end).toBeGreaterThan(start);
    return src.slice(start, end);
}

describe('withShellsDirty marks before and after the write', () => {
    const helper = method('private async withShellsDirty<T>(', '\n    }\n');

    test('marks on entry, and again in a finally', () => {
        const first = helper.indexOf('this.markShellsDirty(ids)');
        const write = helper.indexOf('await write()');
        const fin = helper.indexOf('finally');
        const second = helper.indexOf('this.markShellsDirty(ids)', fin);
        expect(first).toBeGreaterThan(-1);
        expect(write).toBeGreaterThan(first);
        expect(fin).toBeGreaterThan(write);
        expect(second).toBeGreaterThan(fin);
    });
});

describe('every mutator re-marks once its write is done', () => {
    test('saveConversations goes through withShellsDirty', () => {
        const m = method('async saveConversations(conversations: Conversation[]): Promise<void> {',
            'private async _saveConversationsUnmarked(');
        expect(m).toMatch(/this\.withShellsDirty\(ids, \(\) => this\._saveConversationsUnmarked\(conversations\)\)/);
    });

    test('saveConversation goes through withShellsDirty', () => {
        const m = method('async saveConversation(conversation: Conversation): Promise<void> {',
            'private async _saveConversationUnmarked(');
        expect(m).toMatch(/this\.withShellsDirty\(/);
        expect(m).toMatch(/this\._saveConversationUnmarked\(conversation\)/);
    });

    test('the unmarked bodies are not reachable except through the wrappers', () => {
        expect(src.match(/this\._saveConversationsUnmarked\(/g)).toHaveLength(1);
        expect(src.match(/this\._saveConversationUnmarked\(/g)).toHaveLength(1);
    });

    test('deleteConversation marks when its transaction completes', () => {
        const m = method('async deleteConversation(id: string): Promise<void> {',
            'async getConversations(): Promise<Conversation[]> {');
        expect(m).toMatch(/tx\.oncomplete = \(\) => \{ this\.markShellDirty\(id\); resolve\(\); \};/);
        // Positive control: the mark on entry is kept, so a read that starts
        // after the delete was requested still re-reads the id.
        expect(m.indexOf('this.markShellDirty(id)')).toBeLessThan(m.indexOf('store.delete(id)'));
    });

    test('moveConversationToFolder marks when its put succeeds', () => {
        const m = method('async moveConversationToFolder(conversationId: string, folderId: string | null): Promise<boolean> {',
            'async repairDatabase(): Promise<void> {');
        expect(m).toMatch(/putRequest\.onsuccess = \(\) => \{ this\.markShellDirty\(conversationId\); resolve\(true\); \};/);
    });
});

describe('a full rebuild keeps marks made while it was scanning', () => {
    const shells = method('async getConversationShells(): Promise<Conversation[]> {',
        'private async handleMissingStore(): Promise<boolean> {');
    const rebuild = shells.slice(shells.indexOf('// Full rebuild: cursor-scan everything'));

    test('the rebuild section was found', () => {
        expect(rebuild.length).toBeGreaterThan(100);
    });

    test('it snapshots the dirty ids before the scan and removes only those', () => {
        const snap = rebuild.indexOf('const dirtyBeforeScan = Array.from(this.shellCacheDirtyIds);');
        const scan = rebuild.indexOf('await readFn()');
        expect(snap).toBeGreaterThan(-1);
        expect(scan).toBeGreaterThan(snap);
        expect(rebuild).toMatch(/for \(const id of dirtyBeforeScan\) this\.shellCacheDirtyIds\.delete\(id\);/);
        expect(rebuild).not.toMatch(/this\.shellCacheDirtyIds\.clear\(\)/);
    });
});
