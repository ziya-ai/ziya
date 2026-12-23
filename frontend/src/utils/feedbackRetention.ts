/**
 * Retention store for mid-stream feedback that has been handed to the backend
 * but not yet confirmed injected into the model's conversation.
 *
 * Feedback typed while a turn is streaming goes out over the feedback
 * WebSocket, which queues it per conversation and injects it into that
 * conversation's model context. That path is already independent of what the
 * user is looking at. This store is the browser-side mirror of it: the text is
 * kept until a `feedback_delivered` ack names it, so a turn that ends without
 * consuming it can be recovered as an ordinary new turn.
 *
 * Deliberately a module-level Map rather than component state or context:
 *
 *  - Keyed by conversation, so feedback typed into one conversation is never
 *    replaced or resubmitted by activity in another. The single slot this
 *    replaces discarded conversation A's retained text as soon as feedback was
 *    sent in conversation B.
 *  - Independent of mount and of the viewed conversation. Recovery must fire
 *    when the turn it belongs to ends, not when the user next happens to
 *    navigate back to that conversation.
 *  - `take` removes before it returns, so two observers of the same turn end
 *    (StrictMode's double-invoked effects, or a remount mid-flight) cannot
 *    both resubmit the same text.
 *
 * Scope is the browser window, which is the correct boundary: the window that
 * sent the feedback holds the only copy, so it owns the recovery.
 */

/**
 * The executor caps its ack at 80 characters
 * (`{'type': 'feedback_delivered', 'message': fb_msg[:80]}`), so an ack at or
 * above this length cannot be matched against the text that produced it.
 */
export const EXECUTOR_ACK_CAP = 80;

/** Dispatched on `document` after retained feedback is resubmitted. */
export const FEEDBACK_RESUBMITTED_EVENT = 'feedbackResubmitted';

export interface FeedbackResubmittedDetail {
  conversationId: string;
  texts: string[];
}

interface RetainedFeedback {
  /** Sent as feedback_id; '' when the caller supplied none. */
  id: string;
  text: string;
}

const retained = new Map<string, RetainedFeedback[]>();

const listeners = new Set<() => void>();

function notifyChanged(): void {
  listeners.forEach(listener => listener());
}

/**
 * Be told when any conversation's retained feedback changes. The store is a
 * plain module, so a component showing its contents subscribes here (with
 * useSyncExternalStore) instead of relying on some other state change to
 * re-render it. Returns the unsubscribe function.
 */
export function subscribeFeedbackRetention(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

let feedbackSeq = 0;

/**
 * An id for one feedback message, unique within this window. The composer
 * sends it as `feedback_id` and records it here; the delivery ack returns it.
 */
export function newFeedbackId(): string {
  feedbackSeq += 1;
  return `fb-${Date.now().toString(36)}-${feedbackSeq.toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
}

/** Record feedback accepted by the WebSocket, pending a delivery ack. */
export function recordSentFeedback(conversationId: string, text: string, feedbackId = ''): void {
  if (!conversationId || !text) return;
  const entry: RetainedFeedback = { id: feedbackId, text };
  const existing = retained.get(conversationId);
  if (existing) existing.push(entry);
  else retained.set(conversationId, [entry]);
  notifyChanged();
}

/**
 * Retire whatever a delivery ack names, for the conversation the ack belongs
 * to. Callers must pass the ACK's conversation, not the viewed one: gating
 * this on what was on screen meant an ack arriving while the user was
 * elsewhere retired nothing, and the turn-end recovery then resubmitted
 * feedback the model had already been given.
 *
 * An ack that carries `feedbackIds` retires exactly those messages and nothing
 * else. Matching on the ack's text preview instead retired a short message
 * ("ok") whenever another delivered message contained it, and cleared the
 * whole queue on any ack of 80 characters or more; both lost feedback the
 * model never received. An empty id list retires nothing: the delivered
 * feedback came from somewhere other than this window's composer.
 *
 * Without `feedbackIds` (a backend that predates them) the text preview is all
 * there is: an untruncated ack retires the texts it contains, and a truncated
 * one clears everything, since a duplicate send reaches the model twice.
 */
export function retireDeliveredFeedback(
  conversationId: string,
  ackMessage: string,
  feedbackIds?: readonly string[] | null,
): void {
  const entries = retained.get(conversationId);
  if (!entries) return;
  let remaining: RetainedFeedback[];
  if (Array.isArray(feedbackIds)) {
    const acked = new Set(feedbackIds.map(String));
    remaining = entries.filter(e => !(e.id && acked.has(e.id)));
  } else {
    const ack = ackMessage || '';
    remaining = ack.length >= EXECUTOR_ACK_CAP
      ? []
      : entries.filter(e => !ack.includes(e.text));
  }
  if (remaining.length === 0) retained.delete(conversationId);
  else retained.set(conversationId, remaining);
  if (remaining.length !== entries.length) notifyChanged();
}

/** Read without consuming — for the composer's status chip. */
export function peekRetainedFeedback(conversationId: string): readonly string[] {
  return (retained.get(conversationId) ?? []).map(e => e.text);
}

export function hasRetainedFeedback(conversationId: string): boolean {
  return (retained.get(conversationId)?.length ?? 0) > 0;
}

/** How many feedback messages of a conversation are waiting for the model. */
export function retainedFeedbackCount(conversationId: string): number {
  return retained.get(conversationId)?.length ?? 0;
}

/**
 * Text of the composer's "queued" chip for a conversation. The count is shown
 * only when more than one feedback message is waiting: "Queued (3)".
 */
export function queuedChipLabel(conversationId: string): string {
  const n = retainedFeedbackCount(conversationId);
  return `📤 Queued${n > 1 ? ` (${n})` : ''} — awaiting model…`;
}

/**
 * Claim a conversation's retained feedback for recovery. Atomic: the entry is
 * removed before the texts are returned, so a repeated observation of the same
 * turn end gets nothing.
 */
export function takeRetainedFeedback(conversationId: string): string[] {
  const entries = retained.get(conversationId);
  retained.delete(conversationId);
  if (entries) notifyChanged();
  return entries ? entries.map(e => e.text) : [];
}

/** Drop retained feedback that cannot be recovered (conversation is gone). */
export function discardRetainedFeedback(conversationId: string): void {
  if (retained.delete(conversationId)) notifyChanged();
}

export function __resetFeedbackRetentionForTests(): void {
  retained.clear();
  listeners.clear();
}
