/**
 * The localStorage copy of the sidebar's conversation list (db.ts shell
 * cache), which lets a page load skip the IndexedDB cursor scan.
 *
 * It is one value holding every conversation's metadata, about 1-2 KB each,
 * so at a few thousand conversations it approaches the origin's whole
 * localStorage quota (about 5 M characters).  Two rules follow:
 *
 *   - It may not take more than SHELL_SNAPSHOT_MAX_CHARS.  Everything else
 *     in localStorage (held messages, the flight recorder, preferences)
 *     shares the quota, and a snapshot that just fits leaves them none.
 *   - A snapshot that was not written is removed.  A refused setItem leaves
 *     the previous value in place; that value is unusable five minutes
 *     later and would hold its share of the quota for good (death reports
 *     of 2026-12-11: every held-message write refused at ~4,400
 *     conversations).
 */

export const SHELL_SNAPSHOT_MAX_CHARS = 3_000_000;

export type ShellSnapshotOutcome = 'stored' | 'too_large' | 'failed';

type SnapshotStorage = Pick<Storage, 'setItem' | 'removeItem'>;

function drop(storage: SnapshotStorage, key: string): void {
    try { storage.removeItem(key); } catch { /* storage unavailable */ }
}

export function writeShellSnapshot(
    storage: SnapshotStorage,
    key: string,
    payload: { ts: number; shells: unknown[] },
    maxChars: number = SHELL_SNAPSHOT_MAX_CHARS,
): ShellSnapshotOutcome {
    const json = JSON.stringify(payload);
    if (json.length > maxChars) {
        drop(storage, key);
        return 'too_large';
    }
    try {
        storage.setItem(key, json);
        return 'stored';
    } catch {
        drop(storage, key);
        return 'failed';
    }
}
