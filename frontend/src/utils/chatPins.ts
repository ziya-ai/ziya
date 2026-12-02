/**
 * Sidebar pins.
 *
 * A pin is a field on the record (Conversation.pinned,
 * ConversationFolder.pinned), so it syncs with the record.  The sidebar
 * derives a Set of pinned ids from those records for its sort hash, its
 * comparator and the recency filter's exempt list.
 */

/**
 * `ids` as a Set, reusing `prev` when the membership is the same.  The
 * records the ids come from change identity on every streamed chunk; a new
 * Set each time would invalidate every memo keyed on the pinned set.
 */
export function stableIdSet(prev: Set<string>, ids: Iterable<string>): Set<string> {
  const next = new Set(ids);
  if (next.size !== prev.size) return next;
  for (const id of next) {
    if (!prev.has(id)) return next;
  }
  return prev;
}
