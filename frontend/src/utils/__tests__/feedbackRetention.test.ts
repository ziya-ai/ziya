/**
 * Unit tests for the mid-stream feedback retention store.
 *
 * This store replaced a single `pendingFeedbackRef` slot inside
 * SendChatContainer that held ONE conversation's texts at a time. Two defects
 * followed from that shape, and both are pinned here:
 *
 *   1. Sending feedback in conversation B replaced conversation A's retained
 *      copy outright, so A's text could never be recovered.
 *   2. Recovery was gated on the retained conversation being the one on
 *      screen, which is the opposite of the intended behaviour: feedback
 *      belongs to the conversation it was typed into regardless of where the
 *      user is looking.
 *
 * The store is deliberately a plain module Map so it is independent of mount
 * and of the viewed conversation. `take` is atomic so two observers of the
 * same turn end cannot both resubmit.
 */

import {
    recordSentFeedback,
    retireDeliveredFeedback,
    peekRetainedFeedback,
    hasRetainedFeedback,
    takeRetainedFeedback,
    discardRetainedFeedback,
    EXECUTOR_ACK_CAP,
    __resetFeedbackRetentionForTests,
    queuedChipLabel,
    newFeedbackId,
    subscribeFeedbackRetention,
    retainedFeedbackCount,
} from '../feedbackRetention';
import * as fs from 'fs';
import * as path from 'path';

describe('queued chip label', () => {
    beforeEach(() => __resetFeedbackRetentionForTests());

    it('has no counter for zero or one queued item', () => {
        expect(queuedChipLabel('conv-A')).toBe('📤 Queued — awaiting model…');
        recordSentFeedback('conv-A', 'one');
        expect(queuedChipLabel('conv-A')).toBe('📤 Queued — awaiting model…');
    });

    it('shows the count once more than one item is queued', () => {
        recordSentFeedback('conv-A', 'one');
        recordSentFeedback('conv-A', 'two');
        recordSentFeedback('conv-A', 'three');
        expect(queuedChipLabel('conv-A')).toBe('📤 Queued (3) — awaiting model…');
    });

    it('counts per conversation and follows delivery acks', () => {
        recordSentFeedback('conv-A', 'one');
        recordSentFeedback('conv-A', 'two');
        recordSentFeedback('conv-A', 'three');
        recordSentFeedback('conv-B', 'other');
        expect(queuedChipLabel('conv-B')).not.toContain('(');
        retireDeliveredFeedback('conv-A', 'one');
        expect(queuedChipLabel('conv-A')).toContain('Queued (2)');
    });

    it('is what the composer chip renders', () => {
        const src = fs.readFileSync(
            path.join(__dirname, '../../components/SendChatContainer.tsx'), 'utf8');
        expect(src).toMatch(/feedbackStatus === 'queued' \? queuedChipLabel\(currentConversationId\)/);
        expect(src).not.toContain("'📤 Queued — awaiting model…'");
    });
});

beforeEach(() => {
    __resetFeedbackRetentionForTests();
});

describe('recording', () => {
    it('accumulates multiple sends within one conversation in order', () => {
        recordSentFeedback('conv-A', 'first');
        recordSentFeedback('conv-A', 'second');
        expect(peekRetainedFeedback('conv-A')).toEqual(['first', 'second']);
    });

    it('keeps conversations independent (the silent-replacement defect)', () => {
        recordSentFeedback('conv-A', 'for A');
        recordSentFeedback('conv-B', 'for B');
        expect(peekRetainedFeedback('conv-A')).toEqual(['for A']);
        expect(peekRetainedFeedback('conv-B')).toEqual(['for B']);
    });

    it('ignores empty text and empty conversation ids', () => {
        recordSentFeedback('conv-A', '');
        recordSentFeedback('', 'orphan');
        expect(hasRetainedFeedback('conv-A')).toBe(false);
        expect(hasRetainedFeedback('')).toBe(false);
    });

    it('reports nothing retained for an unknown conversation', () => {
        expect(peekRetainedFeedback('never-seen')).toEqual([]);
        expect(hasRetainedFeedback('never-seen')).toBe(false);
    });
});

describe('retiring on a delivery ack', () => {
    it('retires exactly the text the ack names, leaving the rest', () => {
        recordSentFeedback('conv-A', 'use the other index');
        recordSentFeedback('conv-A', 'and skip the cache');
        retireDeliveredFeedback('conv-A', 'use the other index');
        expect(peekRetainedFeedback('conv-A')).toEqual(['and skip the cache']);
    });

    it('retires every text named by a joined batch ack', () => {
        recordSentFeedback('conv-A', 'alpha');
        recordSentFeedback('conv-A', 'beta');
        // The executor joins a drained batch into one injection.
        retireDeliveredFeedback('conv-A', 'alpha beta');
        expect(hasRetainedFeedback('conv-A')).toBe(false);
    });

    it('clears everything when the ack is truncated and cannot be matched', () => {
        const long = 'x'.repeat(200);
        recordSentFeedback('conv-A', long);
        recordSentFeedback('conv-A', 'also this');
        // Executor caps its ack at EXECUTOR_ACK_CAP characters.
        retireDeliveredFeedback('conv-A', long.slice(0, EXECUTOR_ACK_CAP));
        expect(hasRetainedFeedback('conv-A')).toBe(false);
    });

    it('never touches another conversation, even for identical text', () => {
        recordSentFeedback('conv-A', 'same words');
        recordSentFeedback('conv-B', 'same words');
        retireDeliveredFeedback('conv-B', 'same words');
        expect(peekRetainedFeedback('conv-A')).toEqual(['same words']);
        expect(hasRetainedFeedback('conv-B')).toBe(false);
    });

    it('is a no-op for a conversation holding nothing', () => {
        expect(() => retireDeliveredFeedback('conv-A', 'anything')).not.toThrow();
        expect(hasRetainedFeedback('conv-A')).toBe(false);
    });

    it('retains an unrelated text when the ack names neither of two', () => {
        recordSentFeedback('conv-A', 'alpha');
        retireDeliveredFeedback('conv-A', 'something else entirely');
        expect(peekRetainedFeedback('conv-A')).toEqual(['alpha']);
    });
});

describe('retiring by feedback id', () => {
    it('does not retire a short text contained in another delivered text (the lost "ok")', () => {
        recordSentFeedback('conv-A', 'ok', 'fb-1');
        recordSentFeedback('conv-A', 'look at the other index', 'fb-2');
        retireDeliveredFeedback('conv-A', 'look at the other index', ['fb-2']);
        expect(peekRetainedFeedback('conv-A')).toEqual(['ok']);
    });

    it('text matching DID retire it (the defect, on an ack without ids)', () => {
        recordSentFeedback('conv-A', 'ok', 'fb-1');
        recordSentFeedback('conv-A', 'look at the other index', 'fb-2');
        retireDeliveredFeedback('conv-A', 'look at the other index');
        expect(hasRetainedFeedback('conv-A')).toBe(false);
    });

    it('a long delivered message no longer clears the rest of the queue', () => {
        const long = 'x'.repeat(200);
        recordSentFeedback('conv-A', long, 'fb-1');
        recordSentFeedback('conv-A', 'not delivered yet', 'fb-2');
        retireDeliveredFeedback('conv-A', long.slice(0, EXECUTOR_ACK_CAP), ['fb-1']);
        expect(peekRetainedFeedback('conv-A')).toEqual(['not delivered yet']);
    });

    it('retires every id of a batched ack', () => {
        recordSentFeedback('conv-A', 'alpha', 'fb-1');
        recordSentFeedback('conv-A', 'beta', 'fb-2');
        recordSentFeedback('conv-A', 'gamma', 'fb-3');
        retireDeliveredFeedback('conv-A', 'alpha beta', ['fb-1', 'fb-2']);
        expect(peekRetainedFeedback('conv-A')).toEqual(['gamma']);
    });

    it('distinguishes two messages with the same text', () => {
        recordSentFeedback('conv-A', 'again', 'fb-1');
        recordSentFeedback('conv-A', 'again', 'fb-2');
        retireDeliveredFeedback('conv-A', 'again', ['fb-1']);
        expect(peekRetainedFeedback('conv-A')).toEqual(['again']);
        expect(queuedChipLabel('conv-A')).not.toContain('(');
    });

    it('an empty id list retires nothing (feedback from another sender)', () => {
        recordSentFeedback('conv-A', 'ok', 'fb-1');
        // e.g. a chat_post or a task steer whose text happens to contain "ok"
        retireDeliveredFeedback('conv-A', 'looks ok to me', []);
        expect(peekRetainedFeedback('conv-A')).toEqual(['ok']);
    });

    it('an id this window never sent retires nothing', () => {
        recordSentFeedback('conv-A', 'ok', 'fb-1');
        retireDeliveredFeedback('conv-A', 'ok', ['someone-elses-id']);
        expect(peekRetainedFeedback('conv-A')).toEqual(['ok']);
    });

    it('stays within the ack\'s conversation', () => {
        recordSentFeedback('conv-A', 'ok', 'fb-1');
        retireDeliveredFeedback('conv-B', 'ok', ['fb-1']);
        expect(peekRetainedFeedback('conv-A')).toEqual(['ok']);
    });

    it('take and peek still return plain texts in send order', () => {
        recordSentFeedback('conv-A', 'first', 'fb-1');
        recordSentFeedback('conv-A', 'second', 'fb-2');
        expect(peekRetainedFeedback('conv-A')).toEqual(['first', 'second']);
        expect(takeRetainedFeedback('conv-A')).toEqual(['first', 'second']);
    });

    it('mints distinct ids, including within one millisecond', () => {
        const ids = new Set(Array.from({ length: 500 }, () => newFeedbackId()));
        expect(ids.size).toBe(500);
    });
});

describe('change notification', () => {
    it('tells a subscriber about every change to the queue', () => {
        const seen: number[] = [];
        subscribeFeedbackRetention(() => seen.push(retainedFeedbackCount('conv-A')));
        recordSentFeedback('conv-A', 'one', 'fb-1');
        recordSentFeedback('conv-A', 'two', 'fb-2');
        retireDeliveredFeedback('conv-A', 'one', ['fb-1']);
        takeRetainedFeedback('conv-A');
        expect(seen).toEqual([1, 2, 1, 0]);
    });

    it('is silent when nothing changed', () => {
        recordSentFeedback('conv-A', 'one', 'fb-1');
        const listener = jest.fn();
        subscribeFeedbackRetention(listener);
        retireDeliveredFeedback('conv-A', 'unrelated', ['not-held']);
        retireDeliveredFeedback('conv-B', 'one', ['fb-1']);
        takeRetainedFeedback('never-seen');
        discardRetainedFeedback('never-seen');
        recordSentFeedback('conv-A', '');
        expect(listener).not.toHaveBeenCalled();
    });

    it('notifies on discard, and stops after unsubscribe', () => {
        recordSentFeedback('conv-A', 'one');
        const listener = jest.fn();
        const unsubscribe = subscribeFeedbackRetention(listener);
        discardRetainedFeedback('conv-A');
        expect(listener).toHaveBeenCalledTimes(1);
        unsubscribe();
        recordSentFeedback('conv-A', 'two');
        expect(listener).toHaveBeenCalledTimes(1);
    });

    it('is what the composer subscribes to', () => {
        const src = fs.readFileSync(
            path.join(__dirname, '../../components/SendChatContainer.tsx'), 'utf8');
        expect(src).toMatch(
            /useSyncExternalStore\(\s*subscribeFeedbackRetention,\s*\(\) => retainedFeedbackCount\(currentConversationId\)\)/);
    });
});

describe('taking for recovery', () => {
    it('returns the texts in send order and empties the slot', () => {
        recordSentFeedback('conv-A', 'first');
        recordSentFeedback('conv-A', 'second');
        expect(takeRetainedFeedback('conv-A')).toEqual(['first', 'second']);
        expect(hasRetainedFeedback('conv-A')).toBe(false);
    });

    it('is atomic: a second take yields nothing (the double-submit guard)', () => {
        recordSentFeedback('conv-A', 'only once');
        expect(takeRetainedFeedback('conv-A')).toEqual(['only once']);
        expect(takeRetainedFeedback('conv-A')).toEqual([]);
    });

    it('takes only the named conversation', () => {
        recordSentFeedback('conv-A', 'for A');
        recordSentFeedback('conv-B', 'for B');
        expect(takeRetainedFeedback('conv-A')).toEqual(['for A']);
        expect(peekRetainedFeedback('conv-B')).toEqual(['for B']);
    });

    it('yields nothing for an unknown conversation', () => {
        expect(takeRetainedFeedback('never-seen')).toEqual([]);
    });

    it('yields nothing once the ack has retired the text', () => {
        recordSentFeedback('conv-A', 'delivered already');
        retireDeliveredFeedback('conv-A', 'delivered already');
        expect(takeRetainedFeedback('conv-A')).toEqual([]);
    });

    it('does not expose the internal array for mutation', () => {
        recordSentFeedback('conv-A', 'first');
        const taken = takeRetainedFeedback('conv-A');
        taken.push('injected by caller');
        recordSentFeedback('conv-A', 'second');
        expect(peekRetainedFeedback('conv-A')).toEqual(['second']);
    });
});

describe('discarding', () => {
    it('drops a conversation\'s retained feedback without returning it', () => {
        recordSentFeedback('conv-A', 'abandon me');
        discardRetainedFeedback('conv-A');
        expect(hasRetainedFeedback('conv-A')).toBe(false);
    });

    it('leaves other conversations alone', () => {
        recordSentFeedback('conv-A', 'for A');
        recordSentFeedback('conv-B', 'for B');
        discardRetainedFeedback('conv-A');
        expect(peekRetainedFeedback('conv-B')).toEqual(['for B']);
    });
});
