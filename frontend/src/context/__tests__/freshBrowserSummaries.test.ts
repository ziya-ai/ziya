/**
 * A browser with no IndexedDB conversations builds its list from the
 * server's summaries (the IDB_REPAIR branch of ChatContext's init).
 *
 * Measured 2026-12-24 (scripts/mem_probe/inactive.mjs, fresh profile, saved
 * conversation 80e394b7): the tab's record was { isActive: false,
 * messages: [], no _isShell } while the server's was active with 56
 * messages.  The sidebar logged "present but inactive" and the pane showed
 * "No messages in this conversation yet" for as long as it was watched.
 * The mapping read `s.isActive ?? false`, and a summary has no isActive.
 *
 * Source-anchored: booting ChatProvider drags in IndexedDB and the sync loop.
 */
import * as fs from 'fs';
import * as path from 'path';

const CHAT = fs.readFileSync(path.join(__dirname, '..', 'ChatContext.tsx'), 'utf8');
const start = CHAT.indexOf('const recovered: Conversation[] = serverSummaries.map(s => {');
const end = CHAT.indexOf('setConversations(recovered);', start);
const mapping = CHAT.slice(start, end);

describe('IDB_REPAIR summary mapping', () => {
    it('is found (positive: the branch exists)', () => {
        expect(start).toBeGreaterThan(-1);
        expect(end).toBeGreaterThan(start);
    });

    it('treats a summary without isActive as active', () => {
        expect(mapping).toMatch(/isActive: s\.isActive !== false,/);
        expect(mapping).not.toMatch(/isActive: s\.isActive \?\? false/);
    });

    it('marks a summary with messages as a shell, so opening it loads the body', () => {
        expect(mapping).toMatch(/_isShell: true, _fullMessageCount: count/);
        expect(mapping).toMatch(/\.\.\.shellMarkers,/);
        // An empty conversation takes no marker (utils/conversationShell.ts).
        expect(mapping).toMatch(/count > 0 \?/);
    });
});

describe('the server summary really has no isActive', () => {
    it('ChatSummary does not declare it', () => {
        const model = fs.readFileSync(
            path.resolve(__dirname, '..', '..', '..', '..', 'app', 'models', 'chat.py'), 'utf8');
        const s = model.indexOf('class ChatSummary(BaseModel):');
        expect(s).toBeGreaterThan(-1);
        const next = model.indexOf('\nclass ', s + 1);
        const body = model.slice(s, next === -1 ? undefined : next);
        expect(body).toMatch(/messageCount: int/);
        expect(body).not.toMatch(/^\s+isActive:/m);
    });
});
