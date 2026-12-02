/**
 * Returning to a project whose server sync was the last one to complete.
 *
 * Reported 2026-11-23: move the conversation in view from project X to
 * project Y (the view follows it), switch back to X, and the sidebar is
 * empty.
 *
 * The project-switch effect decided "is this a switch?" from
 * serverSyncedForProject, which only a server sync that got as far as
 * listing chats updates.  syncWithServer returns before that while a
 * conversation in this tab is streaming, while the tab is hidden, and
 * while the server is unreachable.  So X -> Y with a turn running left the
 * ref at X, and Y -> X then read as "same project": PROJECT_CLEAR had
 * emptied the list, the IndexedDB preload was skipped, and the sync was
 * skipped again, leaving an empty sidebar until the stream ended.
 *
 * The decision now also uses the project the effect last ran for.
 * DIRECTION: the first describe block fails without utils/projectSwitchDetect
 * (the module does not exist), and the wiring block fails against the old
 * effect, which never reads listLoadedForProject.
 */
import * as fs from 'fs';
import * as path from 'path';
import { detectProjectSwitch } from '../../utils/projectSwitchDetect';

const X = 'project-x';
const Y = 'project-y';

describe('detectProjectSwitch', () => {
    test('first run: initial load, not a switch', () => {
        const s = detectProjectSwitch(null, null, X);
        expect(s.isActualProjectSwitch).toBe(false);
        expect(s.isInitialLoad).toBe(true);
        expect(s.needsListReset).toBe(true);
        expect(s.outgoingProjectId).toBeNull();
    });

    test('ordinary switch after a completed sync', () => {
        const s = detectProjectSwitch(X, X, Y);
        expect(s.isActualProjectSwitch).toBe(true);
        expect(s.needsListReset).toBe(true);
        expect(s.outgoingProjectId).toBe(X);
    });

    test('the reported case: back to X while Y never completed a sync', () => {
        // X synced; X -> Y ran with a stream live so the ref still says X.
        const s = detectProjectSwitch(Y, X, X);
        expect(s.isActualProjectSwitch).toBe(true);   // preload must run
        expect(s.needsListReset).toBe(true);          // spinner / loaded flag reset
        // The conversation on screen belongs to Y, not to the synced project.
        expect(s.outgoingProjectId).toBe(Y);
    });

    test('switch before any sync has completed is still a switch', () => {
        const s = detectProjectSwitch(X, null, Y);
        expect(s.isActualProjectSwitch).toBe(true);
        expect(s.outgoingProjectId).toBe(X);
    });

    test('same project re-fire after a sync: nothing to do (positive control)', () => {
        const s = detectProjectSwitch(X, X, X);
        expect(s.isActualProjectSwitch).toBe(false);
        expect(s.isInitialLoad).toBe(false);
        expect(s.needsListReset).toBe(false);
    });

    test('same project re-fire before the first sync keeps initial-load behaviour', () => {
        const s = detectProjectSwitch(X, null, X);
        expect(s.isActualProjectSwitch).toBe(false);
        expect(s.isInitialLoad).toBe(true);
        expect(s.needsListReset).toBe(true);
    });
});

describe('the project-switch effect uses it', () => {
    const src = fs.readFileSync(path.join(__dirname, '..', 'ChatContext.tsx'), 'utf8');
    const start = src.indexOf('project-switch effect fired');
    const end = src.indexOf('const preloadForSwitch = async () => {', start);
    const head = src.slice(start, end);

    test('the effect region was found', () => {
        expect(start).toBeGreaterThan(-1);
        expect(end).toBeGreaterThan(start);
    });

    test('the decision comes from detectProjectSwitch and the last-run project', () => {
        expect(head).toMatch(/detectProjectSwitch\(\s*listLoadedForProject\.current,\s*serverSyncedForProject\.current,\s*projectId\)/);
        expect(head).toMatch(/listLoadedForProject\.current = projectId;/);
        expect(head).toMatch(/if \(switchState\.needsListReset\)/);
        expect(head).toMatch(/const isInitialLoad = switchState\.isInitialLoad;/);
        // The old sync-only test must not decide the preload any more.
        expect(head).not.toMatch(/const isActualProjectSwitch = serverSyncedForProject\.current !== null/);
    });

    test('the outgoing conversation is saved under the project actually left', () => {
        expect(head).toMatch(/saveProjectConversationId\(switchState\.outgoingProjectId, currentConversationRef\.current\)/);
    });

    test('the per-invocation switch test inside syncWithServer is unchanged', () => {
        expect(src).toMatch(/const thisIsSwitch = serverSyncedForProject\.current !== null\s*&& serverSyncedForProject\.current !== projectId;/);
    });
});

/**
 * A sync still waiting on listChats for a project the user has since left
 * used to record that project as the synced one when it resumed, after the
 * current project's sync had recorded its own.  Every later 30 s tick then
 * computed thisIsSwitch = true until it reached the same line again, so the
 * switch-only reselection (section 7) could run on a periodic poll.
 */
describe('a stale sync does not record itself as the synced project', () => {
    const src = fs.readFileSync(path.join(__dirname, '..', 'ChatContext.tsx'), 'utf8');
    const start = src.indexOf('const serverChats = await syncApi.listChats(projectId, false);');
    const record = src.indexOf('serverSyncedForProject.current = projectId;', start);
    const between = src.slice(start, record);

    test('the region was found, and it is the only place the ref is set', () => {
        expect(start).toBeGreaterThan(-1);
        expect(record).toBeGreaterThan(start);
        expect(src.match(/serverSyncedForProject\.current = projectId;/g)).toHaveLength(1);
    });

    test('the staleness check sits after both awaits and before the record', () => {
        const shells = between.indexOf('await db.getConversationShells()');
        const guard = between.indexOf('if (isStale()) return;');
        expect(shells).toBeGreaterThan(-1);
        expect(guard).toBeGreaterThan(shells);
        // Before the untagged-conversation migration too: it writes to IDB.
        expect(guard).toBeLessThan(between.indexOf('migrateUntaggedConversations('));
    });
});
