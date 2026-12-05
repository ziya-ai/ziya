/**
 * Pin / flag filter for the conversation sidebar.
 *
 * Like the recency filter (chatTreeRecency.ts) it runs on the OUTPUT of
 * MUIChatHistory's cached tree memo and never mutates its input.
 *
 * Matching rule: ticks of the same kind widen (Red + Blue shows either
 * colour); different kinds narrow (Pinned + Red must be both).
 */
import { CONVERSATION_FLAG_COLORS, CONVERSATION_FLAG_LABELS } from './conversationFlags';
import type { ConversationFolder } from './types';

export interface FlagFilter {
  pinned: boolean;
  colors: string[];
  labels: string[];
}

export const EMPTY_FLAG_FILTER: FlagFilter = { pinned: false, colors: [], labels: [] };

// sessionStorage: the selection belongs to the tab, so a filter left on in
// one tab does not hide conversations in another or in the next session.
export const FLAG_FILTER_STORAGE_KEY = 'ZIYA_CHAT_FLAG_FILTER';

const knownIds = (value: unknown, known: string[]): string[] =>
  Array.isArray(value) ? known.filter(id => value.includes(id)) : [];

export function parseFlagFilter(value: unknown): FlagFilter {
  if (!value || typeof value !== 'object') return EMPTY_FLAG_FILTER;
  const v = value as Record<string, unknown>;
  return {
    pinned: v.pinned === true,
    colors: knownIds(v.colors, CONVERSATION_FLAG_COLORS.map(c => c.id)),
    labels: knownIds(v.labels, CONVERSATION_FLAG_LABELS.map(l => l.id)),
  };
}

export function flagFilterActive(f: FlagFilter): boolean {
  return f.pinned || f.colors.length > 0 || f.labels.length > 0;
}

/** How many kinds are in use (pinned, colour, label): one chip each. */
export function flagFilterKinds(f: FlagFilter): number {
  return (f.pinned ? 1 : 0) + (f.colors.length ? 1 : 0) + (f.labels.length ? 1 : 0);
}

export function loadFlagFilter(): FlagFilter {
  try {
    const raw = sessionStorage.getItem(FLAG_FILTER_STORAGE_KEY);
    return raw ? parseFlagFilter(JSON.parse(raw)) : EMPTY_FLAG_FILTER;
  } catch {
    return EMPTY_FLAG_FILTER;
  }
}

export function saveFlagFilter(f: FlagFilter): void {
  try {
    if (flagFilterActive(f)) sessionStorage.setItem(FLAG_FILTER_STORAGE_KEY, JSON.stringify(f));
    else sessionStorage.removeItem(FLAG_FILTER_STORAGE_KEY);
  } catch { /* storage unavailable */ }
}

export function toggleId(list: string[], id: string): string[] {
  return list.includes(id) ? list.filter(x => x !== id) : [...list, id];
}

type FlaggedConversation = { pinned?: boolean; flagColor?: string | null; flags?: string[] };

/** `inPinnedFolder`: the conversation sits in a pinned folder, or one nested in it. */
export function conversationMatchesFlagFilter(
  conv: FlaggedConversation | null | undefined, f: FlagFilter, inPinnedFolder = false,
): boolean {
  if (f.pinned && !(conv?.pinned === true || inPinnedFolder)) return false;
  if (f.colors.length && !(conv?.flagColor && f.colors.includes(conv.flagColor))) return false;
  if (f.labels.length && !(conv?.flags || []).some(id => f.labels.includes(id))) return false;
  return true;
}

/** Ids of folders that are pinned or nested inside a pinned folder. */
export function effectivelyPinnedFolderIds(folders: ConversationFolder[]): Set<string> {
  const byId = new Map(folders.map(f => [f.id, f]));
  const out = new Set<string>();
  for (const folder of folders) {
    let cur: ConversationFolder | undefined = folder;
    for (let depth = 0; cur && depth < 30; depth++) {
      if (cur.pinned) { out.add(folder.id); break; }
      cur = cur.parentId ? byId.get(cur.parentId) : undefined;
    }
  }
  return out;
}

export function countConversationRows(nodes: any[], depth = 0): number {
  if (depth > 30) return 0;
  let n = 0;
  for (const node of nodes) {
    if (node.conversation) n++;
    if (node.children?.length) n += countConversationRows(node.children, depth + 1);
  }
  return n;
}

export interface FlagUsage {
  pinned: number;
  colors: Record<string, number>;
  labels: Record<string, number>;
}

/** How many conversations carry each pin / colour / label (for the menu). */
export function countFlagUsage(conversations: FlaggedConversation[]): FlagUsage {
  const usage: FlagUsage = { pinned: 0, colors: {}, labels: {} };
  for (const c of conversations) {
    if (c.pinned) usage.pinned++;
    if (c.flagColor) usage.colors[c.flagColor] = (usage.colors[c.flagColor] || 0) + 1;
    for (const id of c.flags || []) usage.labels[id] = (usage.labels[id] || 0) + 1;
  }
  return usage;
}

export interface FlagFilterOptions {
  filter: FlagFilter;
  /** Conversation ids shown whether or not they match (the open conversation). */
  exempt: ReadonlySet<string>;
}

export function applyFlagFilter(
  nodes: any[], opts: FlagFilterOptions,
): { nodes: any[]; hiddenConversations: number } {
  if (!flagFilterActive(opts.filter)) return { nodes, hiddenConversations: 0 };
  let hidden = 0;

  const walk = (list: any[], depth: number, inPinnedFolder: boolean): any[] => {
    if (depth > 30) return list;
    const out: any[] = [];
    for (const node of list) {
      if (node.conversation) {
        const children: any[] = node.children?.length ? walk(node.children, depth + 1, inPinnedFolder) : [];
        const conv = node.conversation;
        const match = opts.exempt.has(conv.id)
          || conversationMatchesFlagFilter(conv, opts.filter, inPinnedFolder);
        // A non-matching conversation with visible descendants stays as their anchor.
        if (!match && children.length === 0) { hidden++; continue; }
        out.push({ ...node, children });
      } else if (node.folder) {
        const children: any[] = node.children?.length
          ? walk(node.children, depth + 1, inPinnedFolder || node.isPinned === true) : [];
        // Folders stay only as paths to matches.
        if (children.length === 0) continue;
        out.push({ ...node, children, conversationCount: countConversationRows(children) });
      } else {
        out.push(node);
      }
    }
    return out;
  };

  return { nodes: walk(nodes, 0, false), hiddenConversations: hidden };
}
