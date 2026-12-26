/**
 * React keys for a conversation's message list, unique within the list.
 *
 * Conversation.tsx keyed each message by its id alone.  When the in-memory
 * list held one id twice, two siblings shared a key; on the next re-order
 * (the progressive window prepending older messages) React's keyed lookup
 * kept one fiber per key and never deleted the other, whose DOM node then
 * stayed in the container under every conversation opened afterwards,
 * including a new one's "No messages" banner, until the page reloaded.
 *
 * The first occurrence keeps the bare id, so keys do not change for a list
 * with no duplicates and a message keeps its key when a duplicate appears
 * after it.
 */

interface Keyed { id?: string }

/** One key per message, by absolute index. */
export function messageRenderKeys(messages: ReadonlyArray<Keyed>): string[] {
  const seen = new Map<string, number>();
  return messages.map((m, i) => {
    const base = m.id || String(i);
    const n = seen.get(base) ?? 0;
    seen.set(base, n + 1);
    return n === 0 ? base : `${base}#${n}`;
  });
}

/** Ids carried by more than one message, each listed once. */
export function duplicateMessageIds(messages: ReadonlyArray<Keyed>): string[] {
  const seen = new Set<string>();
  const dups = new Set<string>();
  for (const m of messages) {
    if (!m.id) continue;
    if (seen.has(m.id)) dups.add(m.id);
    else seen.add(m.id);
  }
  return Array.from(dups);
}
