/**
 * Runs of consecutive posts from other conversations (role `peer`,
 * app/utils/chat_post.py), for the transcript's folded display
 * (components/PeerPostFold.tsx).
 *
 * A run is a maximal sequence of adjacent foldable peer messages.  A notice
 * that carries an action (the supervisor's outage notice) is not foldable:
 * its button has to stay in view, so it ends a run and renders as before.
 *
 * Nothing on the record says whether a post is a report or a later update.
 * The kind is derived: a child's first post in the conversation is its
 * report and its later ones are updates, following the reporting contract
 * (report_footer in app/utils/spawn_join.py).
 */
import { Message } from './types';

export type PeerSenderRole = 'child' | 'parent' | 'peer';
export type PeerPostKind = 'report' | 'update' | 'post' | 'notice';

export interface PeerPostRun {
    /** Id of the run's first message; stable while posts are appended. */
    key: string;
    /** Indices into the conversation's messages, ascending. */
    indices: number[];
    posts: number;
    /** Distinct source conversations, server notices excluded. */
    senders: number;
    allChildren: boolean;
    reports: number;
    updates: number;
    notices: number;
    chars: number;
    firstAt?: number;
    lastAt?: number;
}

export interface PeerPostRuns {
    runAt: Array<PeerPostRun | undefined>;
    kindAt: Array<PeerPostKind | undefined>;
}

export function isFoldablePeerPost(msg: Message | null | undefined): boolean {
    return !!msg && msg.role === 'peer' && !!msg.peerPost && !msg.peerPost.action;
}

export function messageTime(msg: Message): number | undefined {
    const t = (msg as any).timestamp ?? msg._timestamp;
    return typeof t === 'number' && t > 0 ? t : undefined;
}

/**
 * `selfId` is the conversation being shown: a server notice is written with
 * the conversation's own id as its source (_write_notice in spawn_join.py).
 */
export function peerPostRuns(
    messages: Message[],
    selfId: string,
    roleOf: (conversationId: string) => PeerSenderRole,
): PeerPostRuns {
    const runAt: Array<PeerPostRun | undefined> = new Array(messages.length).fill(undefined);
    const kindAt: Array<PeerPostKind | undefined> = new Array(messages.length).fill(undefined);
    const reported = new Set<string>();
    let run: PeerPostRun | undefined;
    let senders = new Set<string>();

    messages.forEach((msg, i) => {
        if (!isFoldablePeerPost(msg)) {
            run = undefined;
            return;
        }
        const post = msg.peerPost!;
        const from = post.fromChatId;
        let kind: PeerPostKind;
        if (from === selfId) kind = 'notice';
        else if (roleOf(from) === 'child') kind = reported.has(from) ? 'update' : 'report';
        else kind = 'post';
        if (kind === 'report') reported.add(from);

        if (!run) {
            run = {
                key: msg.id || `idx-${i}`, indices: [], posts: 0, senders: 0, allChildren: true,
                reports: 0, updates: 0, notices: 0, chars: 0,
            };
            senders = new Set<string>();
        }
        run.indices.push(i);
        run.posts += 1;
        run.chars += (post.text || '').length;
        if (kind === 'notice') {
            run.notices += 1;
        } else {
            senders.add(from);
            run.senders = senders.size;
            if (kind === 'report') run.reports += 1;
            else if (kind === 'update') run.updates += 1;
            else run.allChildren = false;
        }
        const at = messageTime(msg);
        if (at !== undefined) {
            if (run.firstAt === undefined) run.firstAt = at;
            run.lastAt = at;
        }
        runAt[i] = run;
        kindAt[i] = kind;
    });
    return { runAt, kindAt };
}

const plural = (n: number, noun: string) => `${n} ${noun}${n === 1 ? '' : 's'}`;

export function formatChars(n: number): string {
    if (n < 1000) return String(n);
    if (n < 10000) return `${(n / 1000).toFixed(1)}k`;
    return `${Math.round(n / 1000)}k`;
}

export function peerRunLabel(run: PeerPostRun): string {
    if (run.senders === 0) return plural(run.posts, 'notice');
    return `${plural(run.posts, 'post')} from ${plural(run.senders,
        run.allChildren ? 'child conversation' : 'conversation')}`;
}

export function peerRunDetail(run: PeerPostRun): string {
    const parts: string[] = [];
    if (run.reports) parts.push(plural(run.reports, 'report'));
    if (run.updates) parts.push(plural(run.updates, 'update'));
    if (run.notices && run.senders > 0) parts.push(plural(run.notices, 'notice'));
    parts.push(`${formatChars(run.chars)} chars`);
    return parts.join(' · ');
}

/** First non-empty line of a post, without markdown markers. */
export function peerPostPreview(text: string, max = 120): string {
    for (const raw of (text || '').split('\n')) {
        const line = raw.trim().replace(/^(#{1,6}\s+|>\s+|[-*]\s+)/, '').replace(/\*\*|__|`/g, '').trim();
        if (line) return line.length > max ? `${line.slice(0, max - 1)}…` : line;
    }
    return '';
}
