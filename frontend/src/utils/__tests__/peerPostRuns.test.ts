/**
 * Runs of posts from other conversations, for the transcript's folded
 * display (utils/peerPostRuns.ts).
 *
 * Request of 2026-12-08: child reports land in the parent's transcript as
 * full-height blocks (51 posts in 5 conversations, one run of 15 holding
 * 44k characters).  Adjacent posts fold into one line.
 */
import {
    peerPostRuns, peerRunLabel, peerRunDetail, peerPostPreview, formatChars,
    isFoldablePeerPost, PeerSenderRole,
} from '../peerPostRuns';
import { Message } from '../types';

const SELF = 'parent-1';
let seq = 0;
const post = (from: string, text = 'x', extra: Record<string, any> = {}): Message => ({
    id: `m${++seq}`, role: 'peer', content: `[Ziya: posted from conversation …]\n\n${text}`,
    timestamp: 1000 * seq,
    peerPost: { fromChatId: from, fromTitle: `T ${from}`, link: `ziya://chat/${from}`,
                mode: 'context', text, ...extra },
} as any);
const say = (role: 'human' | 'assistant', content = 'hi'): Message =>
    ({ id: `m${++seq}`, role, content } as any);

const roles: Record<string, PeerSenderRole> = { c1: 'child', c2: 'child', up: 'parent' };
const roleOf = (id: string): PeerSenderRole => roles[id] || 'peer';

describe('peerPostRuns', () => {
    it('groups adjacent posts and leaves other messages out', () => {
        const msgs = [say('assistant'), post('c1'), post('c2'), post('c1'), say('assistant'), post('c2')];
        const { runAt, kindAt } = peerPostRuns(msgs, SELF, roleOf);
        expect(runAt[0]).toBeUndefined();
        expect(runAt[4]).toBeUndefined();
        expect(runAt[1]).toBe(runAt[2]);
        expect(runAt[1]).toBe(runAt[3]);
        expect(runAt[1]!.indices).toEqual([1, 2, 3]);
        expect(runAt[1]!.key).toBe(msgs[1].id);
        expect(runAt[5]).not.toBe(runAt[1]);
        expect(runAt[5]!.indices).toEqual([5]);
        expect(kindAt.slice(1, 4)).toEqual(['report', 'report', 'update']);
    });

    it('a child that reported in an earlier run sends an update in a later one', () => {
        const msgs = [post('c1'), say('assistant'), post('c1')];
        const { kindAt, runAt } = peerPostRuns(msgs, SELF, roleOf);
        expect(kindAt).toEqual(['report', undefined, 'update']);
        expect(runAt[2]!.updates).toBe(1);
        expect(runAt[2]!.reports).toBe(0);
    });

    it('counts senders, kinds, size and the time span', () => {
        const msgs = [post('c1', 'aaaa'), post('c2', 'bb'), post('c1', 'c')];
        const run = peerPostRuns(msgs, SELF, roleOf).runAt[0]!;
        expect(run).toMatchObject({ posts: 3, senders: 2, allChildren: true,
                                    reports: 2, updates: 1, notices: 0, chars: 7 });
        expect(run.firstAt).toBe((msgs[0] as any).timestamp);
        expect(run.lastAt).toBe((msgs[2] as any).timestamp);
    });

    it('a post from a conversation that is not a child is a plain post', () => {
        const msgs = [post('up'), post('up'), post('stranger')];
        const { kindAt, runAt } = peerPostRuns(msgs, SELF, roleOf);
        expect(kindAt).toEqual(['post', 'post', 'post']);
        expect(runAt[0]!.allChildren).toBe(false);
        expect(runAt[0]!.senders).toBe(2);
    });

    it('a server notice (its source is the conversation itself) is not a sender', () => {
        const msgs = [post('c1'), post(SELF, 'all 1 have finished')];
        const { kindAt, runAt } = peerPostRuns(msgs, SELF, roleOf);
        expect(kindAt).toEqual(['report', 'notice']);
        expect(runAt[0]).toMatchObject({ posts: 2, senders: 1, notices: 1 });
    });

    it('a notice with an action is not folded and ends the run', () => {
        const outage = post(SELF, 'expired', { action: { kind: 'resume_outage', rootId: SELF } });
        expect(isFoldablePeerPost(outage)).toBe(false);
        const msgs = [post('c1'), outage, post('c2')];
        const { runAt } = peerPostRuns(msgs, SELF, roleOf);
        expect(runAt[1]).toBeUndefined();
        expect(runAt[0]).not.toBe(runAt[2]);
        expect(runAt[0]!.indices).toEqual([0]);
    });

    it('a peer-role message without a peerPost block is left alone', () => {
        const bare = { id: 'b', role: 'peer', content: 'x' } as any;
        expect(peerPostRuns([bare], SELF, roleOf).runAt[0]).toBeUndefined();
    });
});

describe('labels', () => {
    const runOf = (msgs: Message[]) => peerPostRuns(msgs, SELF, roleOf).runAt[0]!;

    it('names children when every sender is one', () => {
        const run = runOf([post('c1', 'a'.repeat(2500)), post('c2'), post('c1')]);
        expect(peerRunLabel(run)).toBe('3 posts from 2 child conversations');
        expect(peerRunDetail(run)).toBe('2 reports · 1 update · 2.5k chars');
    });

    it('says conversation, singular, for one non-child sender', () => {
        const run = runOf([post('up'), post('up')]);
        expect(peerRunLabel(run)).toBe('2 posts from 1 conversation');
        expect(peerRunDetail(run)).toBe('2 chars');
    });

    it('a run of notices alone says so', () => {
        expect(peerRunLabel(runOf([post(SELF), post(SELF)]))).toBe('2 notices');
    });

    it('formats sizes', () => {
        expect([formatChars(712), formatChars(3392), formatChars(44213)]).toEqual(['712', '3.4k', '44k']);
    });

    it('previews the first non-empty line without markdown markers', () => {
        expect(peerPostPreview('\n\n# Test repair report: group `composer`\n\nFive suites.'))
            .toBe('Test repair report: group composer');
        expect(peerPostPreview('**Update** to my earlier post')).toBe('Update to my earlier post');
        expect(peerPostPreview('a'.repeat(300), 20)).toBe(`${'a'.repeat(19)}…`);
        expect(peerPostPreview('')).toBe('');
    });
});
