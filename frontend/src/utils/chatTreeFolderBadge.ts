/**
 * Pure helpers for folder rows in the conversation tree (MUIChatHistory).
 *
 * Kept out of the component so the rules are unit-testable:
 *  - what a folder row's trailing badge says,
 *  - which folder row is the current "target" (where New chat / New folder
 *    will land) and should be outlined,
 *  - which parent must be expanded so a newly created child is visible.
 */

import { unreadMark } from './unreadOutcome';

export interface FolderBadgeInput {
  /** Conversations in this folder AND all descendants (already rolled up). */
  conversationCount: number;
  /** Direct child folders. */
  subfolderCount: number;
  /** Node has any children (folders or conversations). */
  hasChildren: boolean;
  isTaskPlanFolder: boolean;
}

export type FolderBadge =
  | { kind: 'count'; text: string }
  | { kind: 'empty'; text: string }
  | null;

/**
 * Trailing caption for a folder row.
 *
 * A folder whose only descendants are folders used to render nothing: its
 * rolled-up conversation count was 0 (so no "(N)") and it had children (so
 * no "(empty)").  Subfolders are now counted so such a folder reads
 * "(2 folders)" rather than looking identical to one with nothing in it.
 */
export function folderBadge(input: FolderBadgeInput): FolderBadge {
  const parts: string[] = [];
  if (input.conversationCount > 0) parts.push(String(input.conversationCount));
  if (input.subfolderCount > 0) {
    parts.push(`${input.subfolderCount} folder${input.subfolderCount === 1 ? '' : 's'}`);
  }
  if (parts.length > 0) return { kind: 'count', text: `(${parts.join(' · ')})` };
  if (!input.isTaskPlanFolder && !input.hasChildren) return { kind: 'empty', text: '(empty)' };
  return null;
}

/** Direct child folders of a tree node. */
export function countDirectSubfolders(children: ReadonlyArray<{ folder?: unknown }> | undefined): number {
  if (!children) return 0;
  let n = 0;
  for (const c of children) if (c.folder) n++;
  return n;
}

/**
 * Whether a row is the current target folder — the folder that New chat /
 * New folder will create into.  Clicking a folder moves this pointer
 * without changing the open conversation, so it needs its own visual,
 * distinct from the active-conversation highlight.
 */
export function isTargetFolderRow(
  isFolder: boolean,
  nodeId: string,
  currentFolderId: string | null | undefined,
): boolean {
  return isFolder && !!currentFolderId && nodeId === currentFolderId;
}

/**
 * Expanded-node list after creating a child under ``parentId``.  A collapsed
 * parent would otherwise swallow the new child with no visible change.
 * ``null`` parent (root) needs nothing.
 */
export function withParentExpanded(expanded: ReadonlyArray<string>, parentId: string | null): string[] {
  if (!parentId) return [...expanded];
  if (expanded.includes(parentId)) return [...expanded];
  return [...expanded, parentId];
}

/** Why a conversation is waiting on the user: a tool approval, a
 *  context-window choice, diffs to apply, or a task's question. */
export type WaitReason = 'consent' | 'context' | 'apply' | 'question';
/** Display order. */
export const WAIT_REASONS: ReadonlyArray<WaitReason> = ['consent', 'context', 'apply', 'question'];

/** What a COLLAPSED folder row shows on behalf of its descendants. */
export interface FolderStatusRollup {
  /** Descendant conversations whose turn completed while the user was away. */
  unread: number;
  /** Descendants whose unread turn was stopped or interrupted. */
  interrupted: number;
  /** Descendants whose unread turn ended with an error. */
  failed: number;
  /** Descendants with an unread post from another conversation. */
  posted: number;
  /** Descendant conversations currently streaming a reply. */
  processing: number;
  /** Waits on the user among descendants: the sum of `waitingBy`.  A held
   *  turn is never also counted as processing or as finished. */
  waiting: number;
  /** The same, per reason.  `question` is the descendants' task runs
   *  awaiting input (also still in `counts`). */
  waitingBy: Record<WaitReason, number>;
  /** Run-status counts summed over descendants; RunStatusGears `counts` input. */
  counts: Record<string, number>;
}

export interface FolderStatusContext {
  currentConversationId?: string | null;
  streamingIds: ReadonlySet<string>;
  /** True for a streaming conversation whose turn is held for the user. */
  isWaitingOnUser?: (conversationId: string) => boolean;
  /** Of those, true when the hold is a tool approval (else it is the
   *  context recovery card). */
  isAwaitingConsent?: (conversationId: string) => boolean;
  /** True for a streaming conversation held until its diffs are applied
   *  (design/await-diff-apply.md): its row shows the amber check. */
  isAwaitingApply?: (conversationId: string) => boolean;
  /** What the server's running-turn poll says a conversation waits on
   *  (utils/serverWaitStore.ts).  Counted whether or not the conversation
   *  is in streamingIds, and ahead of the stream-fed predicates. */
  serverWait?: (conversationId: string) => Exclude<WaitReason, 'question'> | null;
  /** conversationId -> status -> count, from the project-wide run-status index. */
  runStatusCounts: Readonly<Record<string, Readonly<Record<string, number>>>>;
}

interface RollupNode {
  folder?: unknown;
  taskPlan?: unknown;
  conversation?: { id?: string; hasUnreadResponse?: boolean; unreadOutcome?: string | null } | null;
  children?: ReadonlyArray<RollupNode>;
}

/**
 * Aggregate descendant status onto a folder.
 *
 * A collapsed folder used to show only its count, so a chat inside it that
 * finished, is processing, or has a run in flight was invisible until the
 * folder was opened.  Walks nested folders and conversation-anchored
 * children (delegates, forks) alike.  The open conversation is never
 * unread: it is being read.  Returns null when there is nothing to show,
 * so the row renders no empty cluster.  Depth-bounded like the other
 * tree walks; a cyclic tree terminates.
 */
export function rollUpFolderStatus(node: RollupNode, ctx: FolderStatusContext): FolderStatusRollup | null {
  const acc: FolderStatusRollup = { unread: 0, interrupted: 0, failed: 0, posted: 0, processing: 0, waiting: 0,
    waitingBy: { consent: 0, context: 0, apply: 0, question: 0 }, counts: {} };
  const seen = new Set<RollupNode>();
  const walk = (n: RollupNode, depth: number): void => {
    if (depth > 20 || !n.children || seen.has(n)) return;
    seen.add(n);
    for (const child of n.children) {
      if (child.folder || child.taskPlan) { walk(child, depth + 1); continue; }
      const id = child.conversation?.id;
      if (id) {
        if (id !== ctx.currentConversationId) {
          const mark = unreadMark(child.conversation);
          if (mark === 'complete') acc.unread++;
          else if (mark === 'interrupted') acc.interrupted++;
          else if (mark === 'error') acc.failed++;
          else if (mark === 'posted') acc.posted++;
        }
        const serverWait = ctx.serverWait?.(id) ?? null;
        if (serverWait) acc.waitingBy[serverWait]++;
        else if (ctx.streamingIds.has(id)) {
          if (ctx.isAwaitingApply?.(id)) acc.waitingBy.apply++;
          else if (ctx.isWaitingOnUser?.(id)) acc.waitingBy[ctx.isAwaitingConsent?.(id) ? 'consent' : 'context']++;
          else acc.processing++;
        }
        const counts = ctx.runStatusCounts[id];
        if (counts) {
          for (const status of Object.keys(counts)) {
            const c = counts[status];
            if (c > 0) acc.counts[status] = (acc.counts[status] || 0) + c;
          }
        }
      }
      if (child.children) walk(child, depth + 1);
    }
  };
  walk(node, 0);
  acc.waitingBy.question = acc.counts.awaiting_input || 0;
  acc.waiting = WAIT_REASONS.reduce((n, r) => n + acc.waitingBy[r], 0);
  if (acc.unread === 0 && acc.interrupted === 0 && acc.failed === 0 && acc.posted === 0 && acc.processing === 0
      && acc.waiting === 0 && Object.keys(acc.counts).length === 0) return null;
  return acc;
}
