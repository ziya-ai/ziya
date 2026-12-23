/**
 * Handoff chains in the sidebar: one depth, joined by a bracket
 * (design/conversation-handoff.md, "Chat list").
 *
 * Every other lineage kind nests a child under its source.  A handoff chain
 * is a sequence, not a tree, and nesting it cost one indent per hop: titles
 * were clipped by the fourth segment and an automatic chain can run to ten.
 * The segments of a chain are therefore siblings, in order, in the list that
 * holds the chain's first segment, and a rail down the left edge joins them.
 * Indentation keeps its one meaning: a fork, branch or spawned child of a
 * segment still nests under that segment.
 *
 * A chain longer than CHAIN_FOLD_MIN - 1 folds its middle behind one line.
 * The first segment and the last CHAIN_FOLD_TAIL are always listed, as is
 * any segment whose subtree holds the open conversation or is running or
 * unread.  No segment is ever removed from the tree, only from the view.
 *
 * Pure: no React, no storage.
 */
import { handoffSegmentOrdinals } from './lineage';
import type { HandoffOrdinalLike, SegmentOrdinal } from './lineage';
import type { ChildFoldContext } from './chatTreeChildren';

export interface HandoffChainInfo {
    /** Conversation id of the chain's first segment. */
    rootId: string;
    /** 1-based position in the chain. */
    index: number;
    /** Chain length. */
    total: number;
}

/** Chains this long, or longer, fold their middle. */
export const CHAIN_FOLD_MIN = 6;
/** Segments at the end of a chain that are never folded. */
export const CHAIN_FOLD_TAIL = 2;

interface TreeNode {
    id: string;
    conversation?: { id: string; hasUnreadResponse?: boolean } | null;
    children?: TreeNode[];
    handoffChain?: HandoffChainInfo;
    [key: string]: any;
}

/**
 * Chain membership for every segment whose whole chain back to its first
 * segment is loaded.  A continuation whose source is not loaded has an
 * ordinal (it is still badged) but no entry here: there is nothing to put
 * it beside.
 */
export function handoffChainInfo(
    conversations: HandoffOrdinalLike[],
    ordinals: Map<string, SegmentOrdinal> = handoffSegmentOrdinals(conversations),
): Map<string, HandoffChainInfo> {
    const byId = new Map(conversations.map(c => [c.id, c]));
    const out = new Map<string, HandoffChainInfo>();
    ordinals.forEach((ord, id) => {
        let cur = byId.get(id);
        let steps = ord.index - 1;
        while (cur && steps > 0) {
            cur = cur.branchedFrom ? byId.get(cur.branchedFrom) : undefined;
            steps--;
        }
        if (cur && ordinals.get(cur.id)?.index === 1) {
            out.set(id, { rootId: cur.id, index: ord.index, total: ord.total });
        }
    });
    return out;
}

/**
 * Ids of every segment of the handoff chain `id` belongs to, in chain
 * order, or [id] when it is in no chain (or its chain is not fully loaded).
 * A chain is listed as one unit in the list that holds its first segment
 * (hoistHandoffChains), so a folder move has to be applied to all of these:
 * a folderId set on one later segment changes nothing on screen.
 */
export function handoffChainSegmentIds(
    conversations: HandoffOrdinalLike[],
    id: string,
): string[] {
    const chains = handoffChainInfo(conversations);
    const info = chains.get(id);
    if (!info) return [id];
    const segments: Array<[number, string]> = [];
    chains.forEach((v, k) => { if (v.rootId === info.rootId) segments.push([v.index, k]); });
    return segments.sort((a, b) => a[0] - b[0]).map(s => s[1]);
}

function containerOf(items: TreeNode[], node: TreeNode, depth = 0): TreeNode[] | null {
    if (depth > 30) return null;
    if (items.indexOf(node) !== -1) return items;
    for (const item of items) {
        if (item.children?.length) {
            const hit = containerOf(item.children, node, depth + 1);
            if (hit) return hit;
        }
    }
    return null;
}

/**
 * Move every later segment of a chain out from under its source and into
 * the list that holds the chain's first segment, and tag each segment node
 * with `handoffChain`.  Then move the children of every segment (forks,
 * branches, spawned children) under the chain's LAST listed segment: a
 * continuation takes over its source's role, so what hung off the source
 * belongs to it, and the segments stack with nothing between them.  Runs
 * after the generic branchedFrom nesting, so it only has to undo that
 * nesting for chain links.  A segment whose node, or whose first segment's
 * node, is not in the tree is left where it is and not tagged.  Returns the
 * number of segment nodes moved.
 */
export function hoistHandoffChains(
    rootItems: TreeNode[],
    nodeOf: { get(conversationId: string): TreeNode | undefined },
    chains: Map<string, HandoffChainInfo>,
): number {
    // In chain order: segment 2 leaves the root's children before segment 3
    // is looked for, so no lookup goes deeper than the tree already was.
    const entries = Array.from(chains.entries()).sort((a, b) => a[1].index - b[1].index);
    const tagged = new Map<string, TreeNode[]>();   // rootId -> segments, in order
    let moved = 0;
    for (const [id, info] of entries) {
        const node = nodeOf.get(id);
        const root = nodeOf.get(info.rootId);
        if (!node || !root) continue;
        if (node !== root) {
            const target = containerOf(rootItems, root);
            const from = containerOf(rootItems, node);
            if (!target || !from) continue;
            if (from !== target) {
                // The first segment must not be inside the segment being moved.
                if (containerOf(node.children ?? [], root)) continue;
                from.splice(from.indexOf(node), 1);
                target.push(node);
                moved++;
            }
        }
        node.handoffChain = info;
        // The first segment included: its children move to the tail too.
        const seg = tagged.get(info.rootId);
        if (seg) seg.push(node); else tagged.set(info.rootId, [node]);
    }
    tagged.forEach(segments => {
        const tail = segments[segments.length - 1];
        for (const seg of segments) {
            if (seg === tail || !seg.children?.length) continue;
            tail.children = [...(tail.children ?? []), ...seg.children];
            seg.children = [];
        }
    });
    return moved;
}

/**
 * Index in `items` of the row after which something anchored to the
 * conversation node `nodeId` belongs (a TaskPlan folder is placed as the
 * sibling after its source): the last listed segment of that node's chain,
 * or the node itself when it is not in a chain.  -1 when it is absent.
 * Without this a folder anchored to segment 1 would sit between 1 and 2.
 */
export function chainAnchorIndex(items: ReadonlyArray<TreeNode>, nodeId: string): number {
    const idx = items.findIndex(n => n?.id === nodeId);
    if (idx === -1) return idx;
    const rootId = items[idx]?.handoffChain?.rootId;
    if (!rootId) return idx;
    let last = idx;
    for (let i = idx + 1; i < items.length; i++) {
        if (items[i]?.handoffChain?.rootId === rootId) last = i;
    }
    return last;
}

/**
 * After a sort, put each chain's segments back together and in order.  The
 * chain takes the place of whichever of its segments sorted first, so it
 * ranks by its pinned, running or most recently used segment.  In place,
 * at every depth; returns `items`.
 */
export function regroupHandoffChains<T extends TreeNode>(items: T[], depth = 0): T[] {
    if (depth > 30) return items;
    const groups = new Map<string, T[]>();
    for (const n of items) {
        const rootId = n?.handoffChain?.rootId;
        if (!rootId) continue;
        const g = groups.get(rootId);
        if (g) g.push(n); else groups.set(rootId, [n]);
    }
    let grouped = false;
    groups.forEach(g => { if (g.length > 1) grouped = true; });
    if (grouped) {
        const out: T[] = [];
        const emitted = new Set<string>();
        for (const n of items) {
            const rootId = n?.handoffChain?.rootId;
            if (!rootId) { out.push(n); continue; }
            if (emitted.has(rootId)) continue;
            emitted.add(rootId);
            const g = groups.get(rootId)!;
            g.sort((a, b) => a.handoffChain!.index - b.handoffChain!.index);
            out.push(...g);
        }
        items.splice(0, items.length, ...out);
    }
    for (const n of items) {
        if (n?.children?.length) regroupHandoffChains(n.children, depth + 1);
    }
    return items;
}

// ── Folding the middle of a long chain ──────────────────────────────────

export interface ChainFoldMarker {
    rootId: string;
    /** Ordinals of the first and last segment the line stands for. */
    from: number;
    to: number;
    /** Segments it stands for. */
    count: number;
    /** True when the chain is expanded: the line then only offers to fold. */
    expanded: boolean;
}

export interface ChainFoldPlan {
    /** Node ids not listed (their subtrees go with them). */
    hidden: Set<string>;
    /** Node id -> the line drawn directly BEFORE that node. */
    markers: Map<string, ChainFoldMarker>;
}

function subtreeHas(n: TreeNode, test: (x: TreeNode) => boolean, depth = 0): boolean {
    if (depth > 30) return false;
    if (test(n)) return true;
    return !!n.children?.some(c => subtreeHas(c, test, depth + 1));
}

/**
 * What one sibling list hides.  `expanded` holds the rootIds of chains the
 * user opened.  Without `ctx` nothing is exempt on account of being open,
 * running or unread.
 */
export function planChainFolds(
    nodes: ReadonlyArray<TreeNode>,
    expanded: ReadonlySet<string>,
    ctx?: ChildFoldContext,
): ChainFoldPlan {
    const plan: ChainFoldPlan = { hidden: new Set(), markers: new Map() };
    const mustShow = (n: TreeNode): boolean => !!ctx && subtreeHas(n, x => {
        const id = x.conversation?.id;
        if (!id) return false;
        return id === ctx.currentConversationId || ctx.activeIds.has(id)
            || !!x.conversation?.hasUnreadResponse;
    });
    let run: { marker: ChainFoldMarker } | null = null;
    for (const n of nodes) {
        const info = n?.handoffChain;
        const foldable = !!info && info.total >= CHAIN_FOLD_MIN
            && info.index >= 2 && info.index <= info.total - CHAIN_FOLD_TAIL;
        if (!foldable || !info) { run = null; continue; }
        const isOpen = expanded.has(info.rootId);
        if (!isOpen && mustShow(n)) { run = null; continue; }
        if (run && run.marker.rootId === info.rootId) {
            run.marker.to = info.index;
            run.marker.count++;
        } else {
            run = { marker: {
                rootId: info.rootId, from: info.index, to: info.index, count: 1,
                expanded: isOpen,
            } };
            plan.markers.set(n.id, run.marker);
        }
        if (!isOpen) plan.hidden.add(n.id);
    }
    return plan;
}

/** Text of a fold line, without its ▸ / ▾. */
export function chainFoldLabel(m: ChainFoldMarker): string {
    const range = m.from === m.to ? `${m.from}` : `${m.from}\u2013${m.to}`;
    return m.count === 1 ? `segment ${range}` : `${m.count} segments (${range})`;
}

// ── The bracket ─────────────────────────────────────────────────────────

export interface ChainRail {
    kind: 'start' | 'mid' | 'end';
    depth: number;
    /** 'chain' (default): joins the segments of a handoff chain.
     *  'child': hangs from a conversation down the rows nested under it;
     *  `depth` is the parent's. */
    tone?: 'chain' | 'child';
}

interface RailRow {
    depth: number;
    chain?: HandoffChainInfo;
}

/**
 * For each visible row, the rail pieces drawn on it.  A chain's rail runs
 * from its first listed segment to its last, through whatever lies between
 * (a segment's children, a fold line).  A chain with one listed segment has
 * no rail.  A row inside a chain that is itself nested in another chain
 * carries both rails.
 */
export function chainRails(rows: ReadonlyArray<RailRow>): ChainRail[][] {
    const span = new Map<string, { first: number; last: number; depth: number }>();
    rows.forEach((row, i) => {
        const rootId = row.chain?.rootId;
        if (!rootId) return;
        const s = span.get(rootId);
        if (s) s.last = i; else span.set(rootId, { first: i, last: i, depth: row.depth });
    });
    const out: ChainRail[][] = rows.map(() => []);
    span.forEach(({ first, last, depth }) => {
        if (first === last) return;
        for (let i = first; i <= last; i++) {
            out[i].push({ kind: i === first ? 'start' : i === last ? 'end' : 'mid', depth });
        }
    });
    return out;
}

interface FamilyRow extends RailRow {
    isFolder?: boolean;
    isDivider?: boolean;
    node?: { conversation?: unknown } | null;
}

/**
 * chainRails, plus a lighter rail for every conversation row that has rows
 * nested under it (forks, branches, spawned children, the line counting
 * hidden children).  It hangs from the parent, with no cap at the top, and
 * ends with a cap on the last nested row.  A parent in a chain and one
 * that is not are treated alike.  Folder rows get none: they have their own
 * open/closed icon.
 */
export function familyRails(rows: ReadonlyArray<FamilyRow>): ChainRail[][] {
    const out = chainRails(rows);
    rows.forEach((row, i) => {
        if (row.isFolder || row.isDivider || !row.node?.conversation) return;
        let last = i;
        while (last + 1 < rows.length && rows[last + 1].depth > row.depth) last++;
        for (let k = i + 1; k <= last; k++) {
            out[k].push({ kind: k === last ? 'end' : 'mid', depth: row.depth, tone: 'child' });
        }
    });
    return out;
}

/** Inline style of one rail piece, positioned inside the row's wrapper. */
export function chainRailStyle(rail: ChainRail): Record<string, string | number> {
    const line = '1.5px solid var(--z-accent)';
    if (rail.tone === 'child') {
        // On the indent guide of the parent's depth, which it covers.
        const child: Record<string, string | number> = {
            position: 'absolute', left: 22 + rail.depth * 20, width: 5,
            borderLeft: line, opacity: 0.4, boxSizing: 'border-box', pointerEvents: 'none',
        };
        if (rail.kind === 'end') return { ...child, top: 0, bottom: '50%', borderBottom: line, borderBottomLeftRadius: 5 };
        return { ...child, top: 0, bottom: 0 };
    }
    const base: Record<string, string | number> = {
        position: 'absolute', left: 6 + rail.depth * 20, width: 5,
        borderLeft: line, opacity: 0.75, boxSizing: 'border-box', pointerEvents: 'none',
    };
    if (rail.kind === 'start') return { ...base, top: '50%', bottom: 0, borderTop: line, borderTopLeftRadius: 5 };
    if (rail.kind === 'end') return { ...base, top: 0, bottom: '50%', borderBottom: line, borderBottomLeftRadius: 5 };
    return { ...base, top: 0, bottom: 0 };
}
