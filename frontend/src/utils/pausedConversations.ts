/**
 * The conversations the server holds paused (Pause children / Pause all;
 * app/utils/spawn_supervisor.py paused_ids).  The sidebar marks a row whose
 * children are paused and its menu offers Resume.
 *
 * A useSyncExternalStore store: read at once when the first subscriber
 * arrives, every POLL_MS while there is one, and after a tree action
 * (refreshPausedConversations).  The snapshot keeps its identity while the
 * ids are the same, so an unchanged poll re-renders nothing.
 */
export const PAUSED_URL = '/api/v1/supervisor/paused';
export const POLL_MS = 20000;

let ids: ReadonlySet<string> = new Set();
const listeners = new Set<() => void>();
let timer: ReturnType<typeof setInterval> | null = null;

export function getPausedConversations(): ReadonlySet<string> {
  return ids;
}

function same(next: string[]): boolean {
  return next.length === ids.size && next.every(id => ids.has(id));
}

/** Read the paused ids.  A failed request keeps what was known.  Never throws. */
export async function refreshPausedConversations(): Promise<void> {
  try {
    const response = await fetch(PAUSED_URL);
    if (!response.ok) return;
    const body = await response.json();
    if (!Array.isArray(body?.paused)) return;
    const next: string[] = body.paused.filter((x: unknown) => typeof x === 'string');
    if (same(next)) return;
    ids = new Set(next);
    listeners.forEach(fn => fn());
  } catch {
    /* offline: keep what was known */
  }
}

export function subscribePausedConversations(listener: () => void): () => void {
  listeners.add(listener);
  if (timer === null) {
    void refreshPausedConversations();
    timer = setInterval(() => { void refreshPausedConversations(); }, POLL_MS);
  }
  return () => {
    listeners.delete(listener);
    if (listeners.size === 0 && timer !== null) {
      clearInterval(timer);
      timer = null;
    }
  };
}

/** For tests. */
export function resetPausedConversations(): void {
  ids = new Set();
  listeners.clear();
  if (timer !== null) {
    clearInterval(timer);
    timer = null;
  }
}
