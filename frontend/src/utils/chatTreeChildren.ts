/**
 * Collapsing a conversation's child conversations in the sidebar.
 *
 * A conversation row can have children: spawned conversations, forks,
 * branches and handoff continuations (MUIChatHistory nests them by
 * branchedFrom).  They were always drawn inline, so a 16-child spawn pushed
 * everything below it off screen with no way to put it away.
 *
 * Every parent starts folded.  The user opens it or folds it another way,
 * and that choice lasts for the page session only: it is not stored, so a
 * reload returns every tree to the folded default.  Three folds:
 *   - 'default':   no child is listed, except the one whose subtree holds
 *                  the conversation on screen (so the selected row is not
 *                  lost on load);
 *   - 'collapsed': the user collapsed it: no child is listed, the one
 *                  holding the conversation on screen included;
 *   - 'finished':  only children that are running or unread are listed,
 *                  and the one holding the conversation on screen.
 * Non-conversation children (task-plan folders) are never hidden.  The
 * hidden children are counted, so a child that finishes while its parent
 * is folded is still reported on the parent's summary line.
 *
 * Pure: runs on the output of the tree memo, like the recency filter, and
 * never mutates a node.
 */

/** How a parent's children are folded right now. */
export type ChildFold = 'default' | 'collapsed' | 'finished';
/** What the user chose for a parent in this page session. */
export type ChildFoldChoice = 'open' | 'collapsed' | 'finished';
/** The user's choices, by parent node id.  A parent with no entry is in
 *  the 'default' fold. */
export type ChildFolds = Readonly<Record<string, ChildFoldChoice>>;

// Where folds were stored before 2026-12-11.  No longer read or written.
export const CHILD_FOLD_STORAGE_KEY = 'ZIYA_CHAT_CHILD_FOLDS';

export interface ChildSummary {
  /** Conversation descendants, at any depth. */
  total: number;
  /** Direct conversation children. */
  direct: number;
  running: number;
  unread: number;
  idle: number;
  /** Descendants the server holds paused.  Absent when none is: counted
   *  beside running / unread / idle, not in place of one of them. */
  paused?: number;
}

export interface ChildFoldContext {
  currentConversationId: string | null | undefined;
  /** Conversations streaming or running a task. */
  activeIds: ReadonlySet<string>;
  /** Conversations the server holds paused (utils/pausedConversations). */
  pausedIds?: ReadonlySet<string>;
}

interface TreeNode {
  id: string;
  conversation?: { id: string; hasUnreadResponse?: boolean } | null;
  children?: TreeNode[];
}

/** Remove the folds an earlier version kept in localStorage. */
export function forgetStoredChildFolds(): void {
  try { localStorage.removeItem(CHILD_FOLD_STORAGE_KEY); } catch { /* storage unavailable */ }
}

/** The fold in force on a parent: undefined when the user opened it,
 *  'default' when the user has not touched it.  With `unfoldedByDefault`
 *  (the sidebar while a filter is on: the filter has already removed the
 *  children that do not match) an untouched parent is open instead. */
export function effectiveChildFold(
  folds: ChildFolds, nodeId: string, unfoldedByDefault = false,
): ChildFold | undefined {
  const choice = folds[nodeId];
  if (choice === 'open') return undefined;
  if (choice) return choice;
  return unfoldedByDefault ? undefined : 'default';
}

/** `folds` with one parent's choice set, or cleared (back to the default
 *  fold) when `fold` is null.  Returns `folds` itself when nothing changes. */
export function withChildFold(folds: ChildFolds, nodeId: string, fold: ChildFoldChoice | null): ChildFolds {
  if ((folds[nodeId] ?? null) === fold) return folds;
  const next: Record<string, ChildFoldChoice> = { ...folds };
  delete next[nodeId];                 // re-inserted last, so it is the newest
  if (fold) next[nodeId] = fold;
  return next;
}

function findNode(nodes: ReadonlyArray<TreeNode>, nodeId: string, depth = 0): TreeNode | null {
  if (depth > 30) return null;
  for (const n of nodes) {
    if (n.id === nodeId) return n;
    if (n.children?.length) {
      const hit = findNode(n.children, nodeId, depth + 1);
      if (hit) return hit;
    }
  }
  return null;
}

/** `folds` with `nodeId` and every parent under it opened.  Every parent
 *  starts folded, so each one needs its own 'open'. */
export function expandAllDescendants(
  folds: ChildFolds, nodes: ReadonlyArray<TreeNode>, nodeId: string,
): ChildFolds {
  const root = findNode(nodes, nodeId);
  if (!root) return withChildFold(folds, nodeId, 'open');
  let next = folds;
  const walk = (n: TreeNode, depth: number) => {
    if (depth > 30) return;
    if (n === root || n.children?.length) next = withChildFold(next, n.id, 'open');
    n.children?.forEach(c => walk(c, depth + 1));
  };
  walk(root, 0);
  return next;
}

const isRunning = (n: TreeNode, ctx: ChildFoldContext) =>
  !!n.conversation && ctx.activeIds.has(n.conversation.id);
// The conversation on screen is being read; its mark is about to clear.
const isUnread = (n: TreeNode, ctx: ChildFoldContext) =>
  !!n.conversation?.hasUnreadResponse && n.conversation.id !== ctx.currentConversationId;

function addTo(acc: ChildSummary, n: TreeNode, ctx: ChildFoldContext, depth: number): void {
  if (depth > 30) return;
  if (n.conversation) {
    acc.total++;
    if (ctx.pausedIds?.has(n.conversation.id)) acc.paused = (acc.paused ?? 0) + 1;
    if (isRunning(n, ctx)) acc.running++;
    else if (isUnread(n, ctx)) acc.unread++;
    else acc.idle++;
  }
  n.children?.forEach(c => addTo(acc, c, ctx, depth + 1));
}

/** Counts over the conversations in `nodes` and everything under them. */
export function summarizeNodes(nodes: ReadonlyArray<TreeNode>, ctx: ChildFoldContext): ChildSummary {
  const acc: ChildSummary = { total: 0, direct: 0, running: 0, unread: 0, idle: 0 };
  for (const n of nodes) {
    if (n.conversation) acc.direct++;
    addTo(acc, n, ctx, 0);
  }
  return acc;
}

/** Counts over a conversation node's children; null when it has no
 *  conversation children (nothing to fold). */
export function summarizeChildren(node: TreeNode, ctx: ChildFoldContext): ChildSummary | null {
  const summary = summarizeNodes(node.children ?? [], ctx);
  return summary.direct > 0 ? summary : null;
}

function subtreeHas(n: TreeNode, test: (x: TreeNode) => boolean, depth = 0): boolean {
  if (depth > 30) return false;
  if (test(n)) return true;
  return !!n.children?.some(c => subtreeHas(c, test, depth + 1));
}

export interface ChildSplit {
  visible: TreeNode[];
  hidden: TreeNode[];
}

/** A conversation node's children, split by what its fold lists. */
export function splitChildren(
  node: TreeNode, fold: ChildFold | undefined, ctx: ChildFoldContext,
): ChildSplit {
  const children = node.children ?? [];
  if (!fold) return { visible: children, hidden: [] };
  // The user's own collapse hides everything.  The other folds keep the
  // path to the conversation on screen.
  const keepCurrent = fold !== 'collapsed';
  const holdsCurrent = (c: TreeNode) => keepCurrent && !!ctx.currentConversationId
    && subtreeHas(c, x => x.conversation?.id === ctx.currentConversationId);
  const needsAttention = (c: TreeNode) =>
    subtreeHas(c, x => isRunning(x, ctx) || isUnread(x, ctx));
  const visible: TreeNode[] = [];
  const hidden: TreeNode[] = [];
  for (const c of children) {
    const keep = !c.conversation                       // a folder: not ours to hide
      || holdsCurrent(c)
      || (fold === 'finished' && needsAttention(c));
    (keep ? visible : hidden).push(c);
  }
  return { visible, hidden };
}

/** Text of the summary line under a folded parent, e.g.
 *  "2 running · 1 unread · 5 idle".  Empty when nothing is hidden. */
export function hiddenSummaryParts(hidden: ChildSummary): Array<{ kind: 'running' | 'unread' | 'idle'; text: string }> {
  const parts: Array<{ kind: 'running' | 'unread' | 'idle'; text: string }> = [];
  if (hidden.running > 0) parts.push({ kind: 'running', text: `${hidden.running} running` });
  if (hidden.unread > 0) parts.push({ kind: 'unread', text: `${hidden.unread} unread` });
  if (hidden.idle > 0) parts.push({ kind: 'idle', text: `${hidden.idle} idle` });
  return parts;
}

export interface LatestActivity {
  /** Epoch milliseconds. */
  at: number;
  id: string;
  title: string;
}

/**
 * The newest activity among the conversations in `nodes` and everything
 * under them, for the line under a folded parent.  It is a record's
 * lastActiveAt (when something last happened in it), not lastAccessedAt
 * (when it was last opened).  null when none carries one.  2026-12-06: a
 * tree folded above its one active conversation looked idle for days.
 */
export function latestActivity(nodes: ReadonlyArray<TreeNode>): LatestActivity | null {
  let best: LatestActivity | null = null;
  const stack: Array<{ n: TreeNode; depth: number }> = nodes.map(n => ({ n, depth: 0 }));
  while (stack.length) {
    const { n, depth } = stack.pop()!;
    if (depth > 30) continue;
    const c = n.conversation as { id: string; lastActiveAt?: number; title?: string } | null | undefined;
    const raw = c?.lastActiveAt ?? 0;
    if (c && raw > 0) {
      const at = raw < 1e12 ? raw * 1000 : raw;
      if (!best || at > best.at) best = { at, id: c.id, title: c.title || (n as any).name || '' };
    }
    n.children?.forEach(child => stack.push({ n: child, depth: depth + 1 }));
  }
  return best;
}
