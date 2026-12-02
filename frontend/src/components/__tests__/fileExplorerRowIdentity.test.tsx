/**
 * MUIFileExplorer must UPDATE its rows, not rebuild them.
 *
 * Observed 2026-11-25 (Opera 140, tab up 4 h): one keydown blocked the main
 * thread for 3,968 ms and the end-of-turn redraw for 1,235 ms.  The DOM held
 * 2,488 file rows, and a MutationObserver saw every one of their buttons and
 * checkboxes receive new children inside a 20 s window: each row had been
 * unmounted and mounted again.
 *
 * Cause: TreeNode was created with React.memo() inside the component body, so
 * each render of the explorer produced a new component type and React threw
 * the whole tree away.  The explorer was also not memoised, so it rendered
 * whenever its parent (FolderTree, which subscribes to the conversation list)
 * rendered, i.e. on every message.
 *
 * These mount the real component.  DOM node identity is the assertion: a
 * remount yields a different element for the same row.
 */
import React from 'react';
import { render, waitFor, act } from '@testing-library/react';

jest.mock('../../context/FolderContext', () => {
    const R = require('react');
    const Ctx = R.createContext(null);
    return { __FolderCtx: Ctx, useFolderContext: () => R.useContext(Ctx) };
});
jest.mock('../../context/ThemeContext', () => ({ useTheme: () => ({ isDarkMode: false }) }));
jest.mock('../../context/ProjectContext', () => ({
    useProject: () => ({ currentProject: { id: 'p', path: '/p' } }),
}));
jest.mock('../AutoAddedFilesButton', () => ({
    AutoAddedFilesButton: () => null,
    RemoveAllFilesButton: () => null,
}));
jest.mock('../../apis/chatApi', () => ({ fetchConfig: jest.fn() }));

// eslint-disable-next-line import/first
import { MUIFileExplorer } from '../MUIFileExplorer';

const { __FolderCtx: FolderCtx } = jest.requireMock('../../context/FolderContext');

const TREE = [
    {
        key: 'src',
        title: 'src',
        children: [
            { key: 'src/a.ts', title: 'a.ts' },
            { key: 'src/b.ts', title: 'b.ts' },
        ],
    },
];

const baseCtx = (over: Record<string, any> = {}) => ({
    treeData: TREE,
    setTreeData: jest.fn(),
    folders: { src: { token_count: 2, children: { 'a.ts': { token_count: 1 }, 'b.ts': { token_count: 1 } } } },
    checkedKeys: [] as string[],
    setCheckedKeys: jest.fn(),
    searchValue: '',
    setSearchValue: jest.fn(),
    expandedKeys: ['src'],
    setExpandedKeys: jest.fn(),
    isScanning: false,
    scanProgress: null,
    scanError: null,
    isSwitchingProject: false,
    getFolderTokenCount: () => 1,
    accurateTokenCounts: {},
    autoAddedFiles: new Set<string>(),
    loadExternalDir: jest.fn(),
    ...over,
});

const Harness = ({ ctx, tick }: { ctx: any; tick: number }) => (
    <div data-tick={tick}>
        <FolderCtx.Provider value={ctx}>
            <MUIFileExplorer />
        </FolderCtx.Provider>
    </div>
);

const box = (key: string) => document.getElementById(`checkbox-${key}`) as HTMLInputElement | null;

beforeEach(() => {
    (global as any).fetch = jest.fn(() =>
        Promise.resolve({ ok: true, json: () => Promise.resolve({ projectRoot: '/p' }) }));
});

const mount = async (ctx: any) => {
    const utils = render(<Harness ctx={ctx} tick={0} />);
    await waitFor(() => expect(box('src/a.ts')).not.toBeNull());
    // Let the mount-time /api/config fetch settle so it cannot land mid-test.
    await act(async () => { await Promise.resolve(); });
    return utils;
};

describe('MUIFileExplorer row identity', () => {
    it('keeps its rows when only the parent re-renders', async () => {
        const ctx = baseCtx();
        const { rerender } = await mount(ctx);
        const before = { dir: box('src'), a: box('src/a.ts'), b: box('src/b.ts') };
        expect(before.dir).not.toBeNull();

        rerender(<Harness ctx={ctx} tick={1} />);

        expect(document.querySelector('[data-tick="1"]')).not.toBeNull(); // the parent did render
        expect(box('src')).toBe(before.dir);
        expect(box('src/a.ts')).toBe(before.a);
        expect(box('src/b.ts')).toBe(before.b);
    });

    it('updates a row in place when the selection changes', async () => {
        const { rerender } = await mount(baseCtx());
        const before = { a: box('src/a.ts'), b: box('src/b.ts') };
        expect(before.a!.checked).toBe(false);

        rerender(<Harness ctx={baseCtx({ checkedKeys: ['src/a.ts'] })} tick={1} />);

        // The change reached the row (a stale memo comparator would hide it)...
        expect(box('src/a.ts')!.checked).toBe(true);
        expect(box('src/b.ts')!.checked).toBe(false);
        // ...and reached it as an update of the same elements.
        expect(box('src/a.ts')).toBe(before.a);
        expect(box('src/b.ts')).toBe(before.b);
    });

    it('updates rows in place when token counts arrive', async () => {
        const { rerender } = await mount(baseCtx());
        const before = box('src/a.ts');

        rerender(<Harness
            ctx={baseCtx({ accurateTokenCounts: { 'src/a.ts': { count: 4321, timestamp: 1 } } })}
            tick={1}
        />);

        expect(document.body.textContent).toContain('4,321'); // the new count is drawn
        expect(box('src/a.ts')).toBe(before);
    });

    it('still collapses a folder, keeping the folder row itself', async () => {
        const { rerender } = await mount(baseCtx());
        const dir = box('src');

        rerender(<Harness ctx={baseCtx({ expandedKeys: [] })} tick={1} />);

        await waitFor(() => expect(box('src/a.ts')).toBeNull());
        expect(box('src')).toBe(dir);
    });
});
