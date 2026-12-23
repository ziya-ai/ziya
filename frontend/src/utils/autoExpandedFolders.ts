/**
 * Folders the file explorer opened on its own to reveal a selection
 * (MUIFileExplorer's auto-expand effect), as opposed to folders the user
 * opened.
 *
 * The explorer opens the ancestors of newly checked files: a restored
 * selection, a conversation switch, an auto-add.  Nothing closed them again,
 * so after the selection changed the tree stayed open on folders with
 * nothing checked under them (41 such folders were observed on one tab).  The explorer now
 * remembers which folders it opened and closes each one once nothing under
 * it is checked.  A folder the user toggles becomes theirs and is never
 * closed for them.
 *
 * Per tab, like ZIYA_EXPANDED_FOLDERS.
 */
import { getTabState, setTabState } from './tabState';

export const AUTO_EXPANDED_KEY = 'ZIYA_AUTO_EXPANDED_FOLDERS';

/** Whether `folder` is checked itself or holds a checked path. */
export function holdsSelection(folder: string, checked: ReadonlyArray<string>): boolean {
    const prefix = `${folder}/`;
    for (const k of checked) {
        if (k === folder || k.startsWith(prefix)) return true;
    }
    return false;
}

/** Folders the explorer opened that no longer hold anything checked. */
export function staleAutoExpanded(auto: ReadonlySet<string>, checked: ReadonlyArray<string>): string[] {
    return Array.from(auto).filter(f => !holdsSelection(f, checked));
}

/**
 * The tab's set.  A tab that predates this record has no entry: every folder
 * it has open is taken as opened by the explorer, which is where nearly all
 * of them came from.  Those that still hold a selection stay open.
 */
export function loadAutoExpanded(expanded: ReadonlyArray<string>): Set<string> {
    try {
        const saved = getTabState(AUTO_EXPANDED_KEY);
        if (saved === null) return new Set(expanded.map(String));
        const parsed = JSON.parse(saved);
        return new Set(Array.isArray(parsed) ? parsed.filter((k: unknown) => typeof k === 'string') : []);
    } catch {
        return new Set();
    }
}

export function saveAutoExpanded(auto: ReadonlySet<string>): void {
    try {
        setTabState(AUTO_EXPANDED_KEY, JSON.stringify(Array.from(auto)));
    } catch {
        /* quota: the set is rebuilt from what the explorer opens next */
    }
}

/** The user opened or closed `folder`: it is theirs from now on. */
export function claimFolder(auto: Set<string>, folder: string): void {
    if (auto.delete(folder)) saveAutoExpanded(auto);
}
