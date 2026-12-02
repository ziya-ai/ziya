/**
 * Persisting "this conversation has been read" (hasUnreadResponse = false).
 *
 * loadConversation clears the flag in React state.  These helpers apply the
 * same change to the stored copies (the IDB record, the shell cache and its
 * localStorage snapshot) WITHOUT touching _version or lastAccessedAt:
 * bumping either would re-sort the sidebar on every click and make the
 * local record look newer than the server's.
 *
 * Both return null when there is nothing to change, so callers can skip the
 * write: most conversation clicks are on rows that are already read.
 */

/** Copy of `rec` with the unread flag cleared, or null if it was not set. */
export function withUnreadCleared<T extends object>(rec: T | null | undefined): T | null {
    if (!rec || (rec as { hasUnreadResponse?: boolean }).hasUnreadResponse !== true) return null;
    return { ...rec, hasUnreadResponse: false };
}

/**
 * Clear the flag on one shell inside a serialized shell-cache snapshot
 * (`{ ts, shells }`).  Returns the new serialized snapshot, or null when the
 * snapshot is missing, malformed, lacks that id, or already has it cleared.
 * `ts` is kept as it is, so the patch does not extend the snapshot's validity.
 */
export function clearUnreadInShellSnapshot(raw: string | null, id: string): string | null {
    if (!raw) return null;
    let parsed: any;
    try {
        parsed = JSON.parse(raw);
    } catch {
        return null;
    }
    if (!parsed || !Array.isArray(parsed.shells)) return null;
    let changed = false;
    const shells = parsed.shells.map((s: any) => {
        if (s?.id !== id) return s;
        const next = withUnreadCleared(s);
        if (!next) return s;
        changed = true;
        return next;
    });
    return changed ? JSON.stringify({ ...parsed, shells }) : null;
}
