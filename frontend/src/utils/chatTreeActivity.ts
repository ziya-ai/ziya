/**
 * Activity that rises through conversation children in the sidebar tree.
 *
 * Conversations nest under the conversation they came from (spawned,
 * forked, handed off).  The folder roll-ups in MUIChatHistory stopped at the
 * first conversation: a folder took its direct conversations' times and
 * running state but not those of their children, and a conversation took
 * nothing from its own.  Reported 2026-12-06: a spawn tree whose only
 * running conversation was three levels down sorted as idle for days.
 *
 * Every conversation node with children gets
 *   descendantActivityTime  the newest time anywhere under it
 *   hasActiveDescendant     something under it is streaming or running a task
 * The folder roll-ups read a child through childActivityTime / childIsActive,
 * so both reach the folders above, and sortComparator reads the two fields.
 * A row's own time is not changed: what is under a folded parent is shown on
 * the line that counts its hidden children (chatTreeChildren.latestActivity).
 */

export interface ActivityNode {
  folder?: unknown;
  taskPlan?: unknown;
  conversation?: { id?: string; lastAccessedAt?: number; lastActiveAt?: number } | null;
  children?: ActivityNode[];
  lastActivityTime?: number;
  descendantActivityTime?: number;
  hasActiveDescendant?: boolean;
}

const isFolderNode = (n: ActivityNode): boolean => !!(n.folder || n.taskPlan);

/** A conversation's own time, as sortComparator reads it. */
export function conversationTime(c: ActivityNode['conversation']): number {
  return Math.max(c?.lastAccessedAt ?? 0, c?.lastActiveAt ?? 0);
}

/** What a child contributes to its parent's activity time. */
export function childActivityTime(child: ActivityNode): number {
  if (isFolderNode(child)) return child.lastActivityTime || 0;
  return Math.max(conversationTime(child.conversation), child.descendantActivityTime || 0);
}

/** Whether a child, or anything under it, is active. */
export function childIsActive(child: ActivityNode, activeIds: ReadonlySet<string>): boolean {
  if (child.hasActiveDescendant === true) return true;
  const id = child.conversation?.id;
  return !isFolderNode(child) && !!id && activeIds.has(id);
}

export function isConversationParent(n: ActivityNode): boolean {
  return !isFolderNode(n) && !!n.conversation && !!n.children?.length;
}

/** What a conversation takes from its children, whose own fields are
 *  already rolled up. */
export function conversationRollup(
  children: ReadonlyArray<ActivityNode>, activeIds: ReadonlySet<string>,
): { time: number; active: boolean } {
  let time = 0;
  let active = false;
  for (const c of children) {
    time = Math.max(time, childActivityTime(c));
    if (childIsActive(c, activeIds)) active = true;
  }
  return { time, active };
}

/** Bottom-up over a freshly built tree, which it mutates: sets the two
 *  fields on every conversation with children.  Folders are left to their
 *  own roll-ups, which run after this one. */
export function rollUpConversationChildren(
  nodes: ActivityNode[], activeIds: ReadonlySet<string>, depth = 0,
): void {
  if (depth > 20) return;
  for (const n of nodes) {
    if (!n.children?.length) continue;
    rollUpConversationChildren(n.children, activeIds, depth + 1);
    if (isConversationParent(n)) {
      const r = conversationRollup(n.children, activeIds);
      n.descendantActivityTime = r.time;
      n.hasActiveDescendant = r.active;
    }
  }
}
