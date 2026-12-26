/**
 * "By package" grouping for the Bench board.  Pure: it files the cards of one
 * lane under where they came from (``item.groups``, supplied by the server:
 * package, then component), so the tree can be asserted without a DOM.
 *
 * An item shipped by one package is filed under it.  An item shipped by
 * several packages is filed once, under "In several packages": filed under
 * each of them, one shared server put a row for every package that ships it
 * into the lane, though nothing else of those packages was there.  Built-in
 * items go under "Ziya".  An item with no package is in no group: the lane
 * draws its card directly, beside the package rows (``looseItems``).
 */
import type { BenchItemView } from '../../hooks/useBench';

export type GroupBy = 'none' | 'package';
export const BUILTIN_GROUP = 'Ziya';
export const SHARED_GROUP = 'In several packages';
export const PATH_SEP = ' › ';

export interface GroupNode {
    label: string;
    /** Labels from the root joined by PATH_SEP; unique within one tree. */
    path: string;
    /** Items filed directly here (not those of child groups). */
    items: BenchItemView[];
    children: GroupNode[];
}

/** The top-level packages that ship this item, A-Z. */
export function packageRoots(item: BenchItemView): string[] {
    const roots = new Set((item.groups ?? []).filter(p => p.length > 0).map(p => p[0]));
    return Array.from(roots).sort((a, b) => a.localeCompare(b));
}

/** Where the item is filed; empty for an item with no package. */
export function groupPaths(item: BenchItemView): string[][] {
    const paths = (item.groups ?? []).filter(p => p.length > 0);
    if (paths.length === 0) return item.provenance === 'builtin' ? [[BUILTIN_GROUP]] : [];
    if (packageRoots(item).length > 1) return [[SHARED_GROUP]];
    return paths;
}

/** True when the server attributed at least one item to a package. */
export function hasPackages(items: BenchItemView[]): boolean {
    return items.some(i => (i.groups ?? []).some(p => p.length > 0));
}

/** The cards in no group: drawn in the lane itself, after the package rows. */
export function looseItems(cards: BenchItemView[]): BenchItemView[] {
    return cards.filter(i => groupPaths(i).length === 0);
}

const rank = (label: string) => (label === SHARED_GROUP ? 1 : label === BUILTIN_GROUP ? 2 : 0);

function sortNodes(nodes: GroupNode[]): GroupNode[] {
    nodes.sort((a, b) => rank(a.label) - rank(b.label) || a.label.localeCompare(b.label));
    nodes.forEach(n => sortNodes(n.children));
    return nodes;
}

/** Packages first (A-Z), then the shared items, then built-ins. */
export function buildPackageTree(cards: BenchItemView[]): GroupNode[] {
    const roots: GroupNode[] = [];
    for (const item of cards) {
        for (const segments of groupPaths(item)) {
            let level = roots;
            let node: GroupNode | undefined;
            let path = '';
            for (const label of segments) {
                path = path ? `${path}${PATH_SEP}${label}` : label;
                node = level.find(n => n.label === label);
                if (!node) {
                    node = { label, path, items: [], children: [] };
                    level.push(node);
                }
                level = node.children;
            }
            if (node && !node.items.some(i => i.key === item.key)) node.items.push(item);
        }
    }
    return sortNodes(roots);
}

/** Every item under a node, each once, children first. */
export function nodeItems(node: GroupNode): BenchItemView[] {
    const seen = new Set<string>();
    const out: BenchItemView[] = [];
    const walk = (n: GroupNode) => {
        n.children.forEach(walk);
        for (const i of n.items) {
            if (!seen.has(i.key)) { seen.add(i.key); out.push(i); }
        }
    };
    walk(node);
    return out;
}

/** How many items sit under each group path, over the given cards.  Given
 * every lane's cards it is the size of the whole package, which a lane's
 * row is compared with ("3 of 28 here"). */
export function pathTotals(cards: BenchItemView[]): Record<string, number> {
    const out: Record<string, number> = {};
    const walk = (n: GroupNode) => { out[n.path] = nodeItems(n).length; n.children.forEach(walk); };
    buildPackageTree(cards).forEach(walk);
    return out;
}

export function countText(items: BenchItemView[]): string {
    const skills = items.filter(i => i.kind === 'skill').length;
    const servers = items.filter(i => i.kind === 'mcp').length;
    const parts: string[] = [];
    if (skills) parts.push(`${skills} skill${skills === 1 ? '' : 's'}`);
    if (servers) parts.push(`${servers} server${servers === 1 ? '' : 's'}`);
    return parts.join(' · ');
}
