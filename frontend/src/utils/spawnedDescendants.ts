/**
 * The conversations deleted together with one conversation: everything
 * chat_spawn started under it, at any depth (`spawnedBy`).
 *
 * Mirrors `delete_tree` in app/utils/spawn_supervisor.py, which does the
 * same on the server; the sidebar uses this to drop the same rows from
 * IndexedDB and from view without waiting for a sync.  Forks and handoff
 * continuations are not spawned by the conversation and are not listed.
 */

export interface SpawnLike {
    id: string;
    spawnedBy?: string;
    handedOffTo?: string;
}

/**
 * Ids spawned under `id`, parents before their children.  Empty when `id`
 * is not in `conversations`, or was handed off to a conversation that is:
 * its children report to the continuation now, so deleting the superseded
 * segment leaves them.
 */
export function spawnedDescendantIds(
    conversations: ReadonlyArray<SpawnLike>, id: string,
): string[] {
    const node = conversations.find(c => c.id === id);
    if (!node) return [];
    const next = node.handedOffTo;
    if (next && next !== id && conversations.some(c => c.id === next)) return [];
    const byParent = new Map<string, string[]>();
    for (const c of conversations) {
        if (!c.spawnedBy) continue;
        const list = byParent.get(c.spawnedBy);
        if (list) list.push(c.id); else byParent.set(c.spawnedBy, [c.id]);
    }
    const out: string[] = [];
    const seen = new Set<string>([id]);
    const todo = [id];
    while (todo.length) {
        for (const child of byParent.get(todo.shift()!) ?? []) {
            if (!seen.has(child)) { seen.add(child); out.push(child); todo.push(child); }
        }
    }
    return out;
}
