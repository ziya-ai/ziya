/**
 * Switching into a project with no conversations must not leave the previous
 * project's conversation on screen.
 *
 * The defect ("Open folder as project..." while a conversation is open): the
 * new project has no shells, so the switch preload's selection chain
 * (follow / global / saved / most recent) matched nothing and left
 * currentConversationId naming the conversation of the project just left.
 * PROJECT_CLEAR had emptied `conversations`, and the currentMessages memo's
 * empty-list branch returns its previous array while the id is unchanged, so
 * the old transcript stayed in the pane with no entry in the sidebar.  The
 * server sync's relocation (section 7) also selects nothing for an empty
 * project.
 *
 * The fix is one more branch in the preload: point the id at an unused
 * placeholder, as the empty-list effect does at startup.  The id change is
 * what makes the memo drop the old messages, so both hops are asserted.
 *
 * Source-level, like moveFollowsConversation.test.ts: the switch effect needs
 * IDB, the server sync and ProjectContext together.
 * DIRECTION: against unpatched code the preload has no placeholder branch.
 */
import * as fs from 'fs';
import * as path from 'path';

const src = fs.readFileSync(path.join(__dirname, '..', 'ChatContext.tsx'), 'utf8');

function slice(text: string, startMarker: string, endMarker: string): string {
    const start = text.indexOf(startMarker);
    expect(start).toBeGreaterThan(-1);
    const end = text.indexOf(endMarker, start + startMarker.length);
    expect(end).toBeGreaterThan(start);
    return text.slice(start, end);
}

describe('project switch into a project with nothing to select', () => {
    const preload = slice(src, 'const preloadForSwitch = async () => {', 'preloadForSwitch();');
    const selection = slice(preload,
        '// Select the appropriate conversation for the new project.',
        "// Hydrate the active conversation's body from IDB right away.");

    test('control: the existing selection branches are still there', () => {
        expect(selection).toMatch(/if \(follow\) \{/);
        expect(selection).toMatch(/else if \(curIsGlobal\)/);
        expect(selection).toMatch(/else if \(savedExists\)/);
        expect(selection).toMatch(/else if \(projectShells\.length > 0\)/);
    });

    test('a final branch replaces the outgoing conversation id with a placeholder', () => {
        const tail = selection.slice(selection.indexOf('else if (projectShells.length > 0)'));
        expect(tail).toMatch(/\} else \{/);
        const last = tail.slice(tail.indexOf('} else {'));
        expect(last).toMatch(/const placeholderId = uuidv4\(\);/);
        expect(last).toMatch(/placeholderConversationIdRef\.current = placeholderId;/);
        expect(last).toMatch(/setCurrentConversationId\(placeholderId\)/);
        // Nothing is hydrated for it: activeId stays null.
        expect(last).not.toMatch(/activeId = /);
    });

    test('no conversation record is created for the placeholder', () => {
        const tail = selection.slice(selection.indexOf('else if (projectShells.length > 0)'));
        const last = tail.slice(tail.indexOf('} else {'));
        expect(last).not.toMatch(/setConversations\(/);
        expect(last).not.toMatch(/queueSave\(/);
    });

    test('seam: an id change is what empties the pane when the list is empty', () => {
        const memo = slice(src, 'const currentMessages = useMemo(',
            '}, [conversations, currentConversationId]);');
        const emptyBranch = memo.slice(0, memo.indexOf('.find('));
        expect(emptyBranch).toMatch(/currentMessagesOwnerRef\.current !== currentConversationId/);
        expect(emptyBranch).toMatch(/if \(refIsForeign\) \{\s*currentMessagesRef\.current = \[\];/);
    });

    test('the outgoing conversation is saved for its own project before the switch', () => {
        const effect = slice(src, 'const switchState = detectProjectSwitch(', 'const preloadForSwitch = async () => {');
        expect(effect).toMatch(
            /saveProjectConversationId\(switchState\.outgoingProjectId, currentConversationRef\.current\)/);
    });
});
