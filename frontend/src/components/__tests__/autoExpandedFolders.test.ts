/**
 * @jest-environment jsdom
 *
 * Folders the file explorer opens on its own close again
 * (utils/autoExpandedFolders.ts; MUIFileExplorer's auto-expand effect).
 *
 * Observed 2026-12-16: a tab had 41 folders open while 3 files were checked.
 * The explorer had opened the ancestors of an earlier selection of 78 files
 * and nothing ever closed them.
 *
 * The pure rules are tested directly.  The wiring into the explorer is
 * checked at source level, as fileExplorerAutoExpand.test.ts does: the
 * effect is inline in a very large component.
 */
import * as fs from 'fs';
import * as path from 'path';
import {
    AUTO_EXPANDED_KEY, claimFolder, holdsSelection, loadAutoExpanded,
    saveAutoExpanded, staleAutoExpanded,
} from '../../utils/autoExpandedFolders';

beforeEach(() => { sessionStorage.clear(); localStorage.clear(); });

describe('holdsSelection', () => {
    it('is true for the folder itself or a path under it, by whole segments', () => {
        expect(holdsSelection('a/b', ['a/b/c.md'])).toBe(true);
        expect(holdsSelection('a/b', ['a/b'])).toBe(true);
        expect(holdsSelection('a/b', ['a/bc/d.md'])).toBe(false);   // a sibling's prefix
        expect(holdsSelection('a/b', ['a/x.md'])).toBe(false);
        expect(holdsSelection('a/b', [])).toBe(false);
    });
});

describe('staleAutoExpanded: the observed tab', () => {
    const open = [
        'audit_1203', 'audit_1203/A27/C_CODE/Q2_SDN/src/KuiperBeamPlanner@mainline',
        'sc117', 'sc117/PHYOOO', 'zoom_1212',
        'seact_1206', 'seact_1206/POST83', 'seact_1206/POST83/patch', 'seact_1206/POST83/patch/v2',
        'seact_1206/POST83/patch/v2/build', 'schedule_inputs',
    ];
    const checked = [
        'schedule_inputs/lmd/nominal.csv',
        'seact_1206/POST83/patch/v2/crs_mac/JP3_STATUS.md',
        'seact_1206/POST83/patch/v2/crs_mac/jp3/SECTION12.md',
    ];

    it('closes what holds nothing checked and keeps the ancestors of the selection', () => {
        const stale = staleAutoExpanded(new Set(open), checked);
        expect(new Set(stale)).toEqual(new Set([
            'audit_1203', 'audit_1203/A27/C_CODE/Q2_SDN/src/KuiperBeamPlanner@mainline',
            'sc117', 'sc117/PHYOOO', 'zoom_1212', 'seact_1206/POST83/patch/v2/build',
        ]));
        for (const kept of ['seact_1206', 'seact_1206/POST83/patch/v2', 'schedule_inputs']) {
            expect(stale).not.toContain(kept);
        }
    });

    it('closes every one of them when nothing is checked', () => {
        expect(staleAutoExpanded(new Set(open), []).length).toBe(open.length);
    });
});

describe('the tab record', () => {
    it('a tab with no record takes its open folders as opened by the explorer', () => {
        expect(loadAutoExpanded(['a', 'a/b'])).toEqual(new Set(['a', 'a/b']));
    });

    it('a saved record is read back instead of the open folders', () => {
        saveAutoExpanded(new Set(['x']));
        expect(JSON.parse(sessionStorage.getItem(AUTO_EXPANDED_KEY)!)).toEqual(['x']);
        expect(loadAutoExpanded(['a', 'x'])).toEqual(new Set(['x']));
    });

    it('an empty saved record means none: the user\'s folders are not taken', () => {
        saveAutoExpanded(new Set());
        expect(loadAutoExpanded(['mine'])).toEqual(new Set());
    });

    it('a folder the user toggles is theirs, and that is saved', () => {
        const auto = new Set(['a', 'b']);
        claimFolder(auto, 'a');
        expect(auto).toEqual(new Set(['b']));
        expect(loadAutoExpanded([])).toEqual(new Set(['b']));
        expect(staleAutoExpanded(auto, [])).toEqual(['b']);       // 'a' is never closed for them
    });

    it('a corrupt record yields an empty set, not a throw', () => {
        sessionStorage.setItem(AUTO_EXPANDED_KEY, '{not json');
        expect(loadAutoExpanded(['a'])).toEqual(new Set());
    });
});

describe('MUIFileExplorer wiring', () => {
    const SRC = fs.readFileSync(path.join(__dirname, '..', 'MUIFileExplorer.tsx'), 'utf8');
    const effect = (() => {
        const start = SRC.indexOf('Compute expanded keys based on selected items');
        expect(start).toBeGreaterThan(0);
        return SRC.slice(start, SRC.indexOf('}, [treeData, checkedKeys]);', start));
    })();

    it('loads the set once from the tab', () => {
        expect(SRC).toMatch(/useState<Set<string>>\(\(\) => loadAutoExpanded\(/);
    });

    it('closes stale folders before the empty-selection early return', () => {
        const close = effect.indexOf('staleAutoExpanded(autoExpanded');
        const early = effect.indexOf('checkedKeys.length === 0) {');
        expect(close).toBeGreaterThan(0);
        expect(early).toBeGreaterThan(close);
        expect(effect).toMatch(/setExpandedKeys\(prev => prev\.filter\(k => !gone\.has/);
    });

    it('does not close a folder under a tree click', () => {
        const close = effect.slice(effect.indexOf('staleAutoExpanded(autoExpanded'));
        expect(close.slice(0, 500)).toMatch(/Date\.now\(\) >= suppressAutoExpandUntilRef\.current/);
    });

    it('records what it opens and merges onto the latest list', () => {
        expect(effect).toMatch(/newExpandedKeys\.forEach\(k => autoExpanded\.add\(k\)\)/);
        expect(effect).toMatch(/setExpandedKeys\(prev => Array\.from\(new Set\(\[\.\.\.prev/);
        expect(effect).not.toMatch(/setExpandedKeys\(mergedKeys\)/);   // the stale-closure write is gone
    });

    it('a toggle by the user claims the folder', () => {
        const toggle = SRC.slice(SRC.indexOf('const handleToggle = useCallback'));
        expect(toggle.slice(0, 400)).toMatch(/claimFolder\(autoExpanded, String\(node\.key\)\)/);
    });
});
