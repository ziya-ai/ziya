/**
 * A message for a conversation that lives in another project goes to that
 * project, never into a new record in the project being viewed.
 *
 * 2026-10-06 / 2026-10-07 (real ~/.ziya): a turn finished after the user
 * switched project.  The conversation was no longer in React state
 * (PROJECT_CLEAR empties it), so addMessageToConversation created a fresh
 * record under the same id, stamped with the viewed project and titled
 * "New Conversation", holding only the final assistant reply, and the
 * dual-write pushed it there.  A human message sent from a pane still
 * pointing at the old id did the same, and grew into a separate 14-message
 * conversation sharing the id (85a232be).
 */
import {
    foreignHomeProject,
    alreadyInRecord,
    appendToHomeProject,
} from '../foreignConversation';

const homes = new Map([['conv-a', 'proj-A']]);

describe('foreignHomeProject', () => {
    it('names the home project of an absent conversation seen elsewhere', () => {
        expect(foreignHomeProject('conv-a', homes, 'proj-B', false)).toBe('proj-A');
    });
    it('is null when the conversation is in the viewed list (globals, normal case)', () => {
        expect(foreignHomeProject('conv-a', homes, 'proj-B', true)).toBeNull();
    });
    it('is null in its own project', () => {
        expect(foreignHomeProject('conv-a', homes, 'proj-A', false)).toBeNull();
    });
    it('is null for a never-seen id, so a genuinely new conversation is still created', () => {
        expect(foreignHomeProject('brand-new', homes, 'proj-B', false)).toBeNull();
    });
    it('is null with no viewed project', () => {
        expect(foreignHomeProject('conv-a', homes, undefined, false)).toBeNull();
    });
});

describe('alreadyInRecord', () => {
    const existing = [
        { id: 'h1', role: 'human', content: 'applied', _timestamp: 1 },
        { id: 's1', role: 'assistant', content: 'Checking that the diff landed', _timestamp: 2 },
    ];
    it('treats a server-persisted assistant reply under another id as present', () => {
        expect(alreadyInRecord(
            { id: 'minted', role: 'assistant', content: 'Checking that the diff landed' },
            existing, 'minted')).toBe(true);
    });
    it('lets a human retype through', () => {
        expect(alreadyInRecord(
            { id: 'minted', role: 'human', content: 'applied', _timestamp: 10 * 60_000 },
            existing, 'minted', )).toBe(false);
    });
    it('a new assistant reply is not present', () => {
        expect(alreadyInRecord({ id: 'm', role: 'assistant', content: 'other' }, existing, 'm')).toBe(false);
    });
});

function deps(over: Partial<Record<string, any>> = {}) {
    const calls: Record<string, any[]> = { saveLocal: [], push: [], hold: [] };
    return {
        calls,
        d: {
            readLocal: over.readLocal ?? (async () => null),
            readServer: over.readServer ?? (async () => null),
            saveLocal: async (c: any) => { calls.saveLocal.push(c); },
            push: async (p: string, c: any) => { calls.push.push([p, c]); },
            hold: (id: string, m: any) => { calls.hold.push([id, m]); },
        },
    };
}

const reply = { id: 'm9', role: 'assistant', content: 'new reply' };

describe('appendToHomeProject', () => {
    it('appends to the local record and pushes it to its HOME project', async () => {
        const local = { id: 'conv-a', projectId: 'proj-A', messages: [{ id: 'h', role: 'human', content: 'q' }] };
        const { d, calls } = deps({ readLocal: async () => local });
        expect(await appendToHomeProject('conv-a', 'proj-A', reply, d, 'm9', 5)).toBe('appended');
        expect(calls.saveLocal).toHaveLength(1);
        expect(calls.saveLocal[0].messages.map((m: any) => m.id)).toEqual(['h', 'm9']);
        expect(calls.saveLocal[0].projectId).toBe('proj-A');
        expect(calls.push).toHaveLength(1);
        expect(calls.push[0][0]).toBe('proj-A');
        expect(calls.hold).toEqual([]);
    });

    it('falls back to the server record when the local one is a shell, and does not write the server shape to IDB', async () => {
        const shell = { id: 'conv-a', projectId: 'proj-A', _isShell: true, messages: [] };
        const server = { id: 'conv-a', projectId: 'proj-A', messages: [{ id: 'h', role: 'human', content: 'q' }] };
        const { d, calls } = deps({ readLocal: async () => shell, readServer: async () => server });
        expect(await appendToHomeProject('conv-a', 'proj-A', reply, d, 'm9')).toBe('appended');
        expect(calls.saveLocal).toEqual([]);
        expect(calls.push[0][1].messages.map((m: any) => m.id)).toEqual(['h', 'm9']);
    });

    it('does not duplicate a reply the server already persisted', async () => {
        const local = { id: 'conv-a', projectId: 'proj-A', messages: [{ id: 'srv', role: 'assistant', content: 'new reply' }] };
        const { d, calls } = deps({ readLocal: async () => local });
        expect(await appendToHomeProject('conv-a', 'proj-A', reply, d, 'm9')).toBe('duplicate');
        expect(calls.saveLocal).toEqual([]);
        expect(calls.push).toEqual([]);
    });

    it('holds the message when no complete record exists anywhere', async () => {
        const { d, calls } = deps({ readLocal: async () => { throw new Error('idb down'); } });
        expect(await appendToHomeProject('conv-a', 'proj-A', reply, d, 'm9')).toBe('held');
        expect(calls.hold).toEqual([['conv-a', reply]]);
        expect(calls.push).toEqual([]);
    });
});
