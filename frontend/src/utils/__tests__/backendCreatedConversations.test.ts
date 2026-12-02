/**
 * Conversations a tool created on the server during a turn (chat_spawn,
 * chat_fork) are added to the sidebar without the full server sync.
 *
 * The defect (2026-11-19): the tool result raised
 * 'conversationOrganizedFromBackend', whose handler called syncWithServer.
 * That sync returns at once while any conversation in the tab is streaming,
 * and the conversation that called the tool is streaming by definition.
 * The children reached the sidebar only when every stream in the tab had
 * ended, by which time a short child had already finished.
 */
import {
    addMissingConversations,
    answerLanded,
    applyOrganizedMetadata,
    refreshSettledConversation,
    settledCreatedIds,
    startedChildIds,
    conversationFromServerChat,
    createdConversationIds,
    createdConversationsProject,
} from '../backendCreatedConversations';

const SPAWN = {
    success: true,
    projectId: 'proj-owner',
    children: [
        { conversationId: 'c-1', title: 'One', kind: 'fork', turnId: 't-1' },
        { conversationId: 'c-2', title: 'Two', kind: 'handoff', turnError: 'x' },
    ],
};
const FORK = {
    success: true,
    conversation: { conversationId: 'f-1', projectId: 'proj-owner', title: 'Fork: X' },
    sourceConversationId: 'src-1',
};

describe('createdConversationIds', () => {
    it('reads every child of a chat_spawn result, started or not', () => {
        expect(createdConversationIds(SPAWN, new Set())).toEqual(['c-1', 'c-2']);
    });

    it('reads the fork of a chat_fork result', () => {
        expect(createdConversationIds(FORK, new Set())).toEqual(['f-1']);
    });

    it('leaves out conversations this tab already has', () => {
        // chat_rename / chat_move return `conversation` for an existing one.
        expect(createdConversationIds(FORK, new Set(['f-1']))).toEqual([]);
        expect(createdConversationIds(SPAWN, new Set(['c-2']))).toEqual(['c-1']);
    });

    it('returns nothing for results that name no conversation', () => {
        for (const r of [null, undefined, 'x', {}, { success: true, folder: { id: 'g' } },
            { children: 'no' }, { children: [{}, { conversationId: 7 }, null] }]) {
            expect(createdConversationIds(r, new Set())).toEqual([]);
        }
    });

    it('does not repeat an id', () => {
        const r = { children: [{ conversationId: 'a' }, { conversationId: 'a' }],
            conversation: { conversationId: 'a' } };
        expect(createdConversationIds(r, new Set())).toEqual(['a']);
    });
});

describe('createdConversationsProject', () => {
    it('is the project the tool wrote to, else the fallback', () => {
        expect(createdConversationsProject(SPAWN, 'cur')).toBe('proj-owner');
        expect(createdConversationsProject(FORK, 'cur')).toBe('proj-owner');
        expect(createdConversationsProject({ children: [] }, 'cur')).toBe('cur');
        expect(createdConversationsProject(null, 'cur')).toBe('cur');
    });
});

describe('conversationFromServerChat', () => {
    const full = {
        id: 'c-1', title: 'One', groupId: 'g-1', projectId: 'proj-owner',
        branchedFrom: 'parent', lineageKind: 'fork', lineageRootId: 'parent',
        spawnedBy: 'parent', _version: 1234, createdAt: 1000, lastActiveAt: 1200,
        lastAccessedAt: 1200, isActive: true,
        messages: [{ id: 'm1', role: 'human', content: 'do it', _timestamp: 1200 }],
    };

    it('is a full record, not a shell, carrying what the sidebar nests by', () => {
        const c: any = conversationFromServerChat(full, 'cur');
        expect(c.id).toBe('c-1');
        expect(c._isShell).toBe(false);
        expect(c.messages).toEqual(full.messages);
        expect(c.branchedFrom).toBe('parent');
        expect(c.lineageKind).toBe('fork');
        expect(c.folderId).toBe('g-1');
        expect(c.projectId).toBe('proj-owner');
        // Equal to the server's: the next sync neither pushes nor refetches.
        expect(c._version).toBe(1234);
        expect(c.isActive).toBe(true);
    });

    it('falls back to the given project when the record names none', () => {
        const { projectId, ...rest } = full;
        expect((conversationFromServerChat(rest, 'cur') as any).projectId).toBe('cur');
    });
});

describe('addMissingConversations', () => {
    const a: any = { id: 'a', title: 'A', messages: [{ content: 'live' }], _version: 9 };
    const b: any = { id: 'b', title: 'B', messages: [], _version: 1 };

    it('appends only conversations that are not in the list', () => {
        const prev = [a];
        const out = addMissingConversations(prev, [b]);
        expect(out.map(c => c.id)).toEqual(['a', 'b']);
        expect(out[0]).toBe(a);
    });

    it('never replaces an existing conversation, whatever its version', () => {
        // The reason the full sync is held back mid-stream: an existing
        // conversation may be the one streaming.
        const newerA: any = { ...a, messages: [], _version: 99 };
        const prev = [a];
        const out = addMissingConversations(prev, [newerA]);
        expect(out).toBe(prev);
        expect(out[0].messages).toEqual([{ content: 'live' }]);
    });

    it('returns the same array when nothing is added, so state does not change', () => {
        const prev = [a, b];
        expect(addMissingConversations(prev, [])).toBe(prev);
        expect(addMissingConversations(prev, [b])).toBe(prev);
    });

    it('adds one copy of a conversation given twice', () => {
        expect(addMissingConversations([a], [b, { ...b }]).map(c => c.id)).toEqual(['a', 'b']);
    });
});

// A rename or move of a conversation the tab already has also arrived
// through the gated sync, so it showed only when streaming ended.
describe('applyOrganizedMetadata', () => {
    const live: any = { id: 'x', title: 'Old', folderId: 'g-1', _version: 50,
        messages: [{ content: 'live' }] };
    const other: any = { id: 'y', title: 'Other', folderId: null, messages: [] };
    const rename = { success: true, conversation: { conversationId: 'x', title: 'New', folderId: 'g-1', _version: 99 } };
    const move = (folderId: any) => ({ success: true, conversation: { conversationId: 'x', title: 'Old', folderId } });

    it('chat_rename changes the title and nothing else', () => {
        const prev = [live, other];
        const out = applyOrganizedMetadata(prev, 'mcp_chat_rename', rename);
        expect(out[0]).toEqual({ ...live, title: 'New' });
        expect(out[0].messages).toBe(live.messages);
        expect(out[0]._version).toBe(50);
        expect(out[1]).toBe(other);
    });

    it('chat_move changes the folder and nothing else, null meaning the top level', () => {
        expect(applyOrganizedMetadata([live], 'chat_move', move('g-2'))[0])
            .toEqual({ ...live, folderId: 'g-2' });
        const toRoot = applyOrganizedMetadata([live], 'chat_move', move(null))[0];
        expect(toRoot).toEqual({ ...live, folderId: null });
        expect(toRoot.title).toBe('Old');
    });

    it('a rename result does not move, and a move result does not rename', () => {
        const r = { success: true, conversation: { conversationId: 'x', title: 'New', folderId: 'g-9' } };
        expect(applyOrganizedMetadata([live], 'chat_rename', r)[0].folderId).toBe('g-1');
        expect(applyOrganizedMetadata([live], 'chat_move', r)[0].title).toBe('Old');
    });

    it('returns the same array when there is nothing to change', () => {
        const prev = [live, other];
        for (const [tool, result] of [
            ['chat_rename', { success: true, conversation: { conversationId: 'x', title: 'Old' } }],
            ['chat_move', move('g-1')],
            ['chat_rename', { success: true, conversation: { conversationId: 'nope', title: 'New' } }],
            ['chat_rename', { success: true, conversation: { conversationId: 'x', title: '  ' } }],
            ['chat_move', { success: true, conversation: { conversationId: 'x' } }],
            ['chat_fork', rename], ['chat_spawn', SPAWN], ['folder_update', rename],
            ['chat_rename', null], [undefined, rename],
        ] as Array<[any, any]>) {
            expect(applyOrganizedMetadata(prev, tool, result)).toBe(prev);
        }
        // Positive control: the same list does change for a real rename.
        expect(applyOrganizedMetadata(prev, 'chat_rename', rename)).not.toBe(prev);
    });

    it('a folder the record never had and the top level are the same place', () => {
        const noFolder: any = { id: 'x', title: 'Old', messages: [] };
        const prev = [noFolder];
        expect(applyOrganizedMetadata(prev, 'chat_move', move(null))).toBe(prev);
    });
});

// A spawned child that finished before this tab attached to its turn kept
// showing only its instruction until every stream in the tab had ended.
describe('settling a created conversation', () => {
    const done = { id: 'c-1', _version: 200, hasUnreadResponse: true, messages: [
        { id: 'm1', role: 'human', content: 'do it' },
        { id: 'm2', role: 'assistant', content: 'answer', turnStatus: 'complete' }] };
    const partial = { ...done, messages: [done.messages[0],
        { id: 'm2', role: 'assistant', content: 'ans', turnStatus: 'streaming' }] };
    const local: any = { id: 'c-1', _version: 100, title: 'One', messages: [done.messages[0]] };

    it('startedChildIds names the children whose turn started', () => {
        expect(startedChildIds(SPAWN)).toEqual(['c-1']);
        expect(startedChildIds(FORK)).toEqual([]);
        expect(startedChildIds(null)).toEqual([]);
    });

    it('settledCreatedIds: not running on the server and not streaming here', () => {
        const pending = ['a', 'b', 'c'];
        expect(settledCreatedIds(pending, new Set(['a']), new Set(['b']))).toEqual(['c']);
        expect(settledCreatedIds(pending, new Set(), new Set())).toEqual(pending);
        expect(settledCreatedIds(pending, new Set(pending), new Set())).toEqual([]);
    });

    it('answerLanded: the record ends with a finished assistant message', () => {
        expect(answerLanded(done)).toBe(true);
        expect(answerLanded(partial)).toBe(false);
        expect(answerLanded({ messages: [done.messages[0]] })).toBe(false);
        expect(answerLanded({ messages: [] })).toBe(false);
        expect(answerLanded(null)).toBe(false);
    });

    it('the answer and the unread mark are taken from the server record', () => {
        const prev = [local];
        const out: any[] = refreshSettledConversation(prev, done, 'p', { streamingHere: false, viewed: false });
        expect(out).not.toBe(prev);
        expect(out[0].messages).toEqual(done.messages);
        expect(out[0].hasUnreadResponse).toBe(true);
        expect(out[0]._version).toBe(200);
    });

    it('a conversation on screen is not marked unread', () => {
        const out: any[] = refreshSettledConversation([local], done, 'p', { streamingHere: false, viewed: true });
        expect(out[0].messages).toEqual(done.messages);
        expect(out[0].hasUnreadResponse).toBe(false);
    });

    it('leaves the list alone in every case where the tab may know better', () => {
        const prev = [local];
        const idle = { streamingHere: false, viewed: false };
        // streaming in this tab: the send pipeline owns it
        expect(refreshSettledConversation(prev, done, 'p', { streamingHere: true, viewed: false })).toBe(prev);
        // the server copy is still a checkpoint
        expect(refreshSettledConversation(prev, partial, 'p', idle)).toBe(prev);
        // not in the list
        expect(refreshSettledConversation(prev, { ...done, id: 'zz' }, 'p', idle)).toBe(prev);
        // the local copy is newer
        const newer = [{ ...local, _version: 999 }];
        expect(refreshSettledConversation(newer, done, 'p', idle)).toBe(newer);
        // the local copy holds a message the server copy lacks
        const longer = [{ ...local, messages: [...done.messages, { id: 'm3', role: 'human', content: 'more' }] }];
        const kept: any[] = refreshSettledConversation(longer, done, 'p', idle);
        expect(kept[0].messages.map((m: any) => m.id)).toEqual(['m1', 'm2', 'm3']);
    });
});
