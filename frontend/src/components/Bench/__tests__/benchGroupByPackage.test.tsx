/**
 * @jest-environment jsdom
 *
 * "By package" grouping: the pure tree, the board rendering it, a package
 * moved as one (menu and drag, with the On hand confirmation), and the
 * panel's selector that turns it on.
 */
import React from 'react';
import { act, fireEvent, render, screen, within } from '@testing-library/react';
import '@testing-library/jest-dom';
import { BenchBoard, BenchBoardModel, OPEN_GROUPS_KEY } from '../BenchBoard';
import { BenchPanel, BenchPanelModel, GROUP_PREF_KEY } from '../BenchPanel';
import { GROUP_DRAG_MIME } from '../PackageLane';
import { mk, mockDataTransfer } from '../benchTestUtils';
import {
    BUILTIN_GROUP, SHARED_GROUP, buildPackageTree, countText, hasPackages, looseItems, nodeItems, packageRoots,
    pathTotals,
} from '../packageTree';
import type { BenchItemView } from '../../../hooks/useBench';

const g = (key: string, groups: string[][], opts: Parameters<typeof mk>[1] = {}): BenchItemView =>
    ({ ...mk(key, { provenance: 'user', ...opts }), groups });

// All default to Within reach except fetch (an MCP server at the kind default).
const items = () => [
    g('skill:shared', [['Big', 'Set'], ['Small', 'Set']]),
    g('skill:own', [['Big']]),
    g('skill:part', [['Big', 'Set']]),
    g('mcp:quip', [['Registry']], { def: 'ondemand' }),
    mk('mcp:fetch', { provenance: 'user' }),
    mk('skill:Concise', { provenance: 'builtin' }),
];

describe('packageTree', () => {
    it('files an item under the one package and component that ships it', () => {
        const tree = buildPackageTree(items());
        const big = tree.find(n => n.label === 'Big')!;
        expect(big.items.map(i => i.key)).toEqual(['skill:own']);
        expect(big.children.map(c => c.path)).toEqual(['Big › Set']);
        expect(big.children[0].items.map(i => i.key)).toEqual(['skill:part']);
    });
    // Reported 2026-12-25: one on-hand server shipped by many packages put a
    // row for each of them into On hand, though nothing else of theirs was there.
    it('files an item shipped by several packages once, and under none of them', () => {
        const tree = buildPackageTree(items());
        const shared = tree.find(n => n.label === SHARED_GROUP)!;
        expect(shared.items.map(i => i.key)).toEqual(['skill:shared']);
        expect(shared.children).toEqual([]);
        expect(tree.find(n => n.label === 'Small')).toBeUndefined();     // only the shared item was Small's
        expect(nodeItems(tree.find(n => n.label === 'Big')!).map(i => i.key)).not.toContain('skill:shared');
        expect(packageRoots(items()[0])).toEqual(['Big', 'Small']);
        expect(packageRoots(items()[1])).toEqual(['Big']);
    });
    it('two components of ONE package are not "several packages"', () => {
        const tree = buildPackageTree([g('skill:two', [['Big', 'A'], ['Big', 'B']])]);
        expect(tree.map(n => n.label)).toEqual(['Big']);
        expect(tree[0].children.map(c => c.items.map(i => i.key))).toEqual([['skill:two'], ['skill:two']]);
    });
    it('an item with no package is in no group: it is a loose card', () => {
        const tree = buildPackageTree(items());
        const filed = tree.flatMap(n => nodeItems(n).map(i => i.key));
        expect(filed).toContain('skill:Concise');                        // a built-in is still filed
        expect(filed).not.toContain('mcp:fetch');
        expect(looseItems(items()).map(i => i.key)).toEqual(['mcp:fetch']);
    });
    it('orders packages first, then the shared items, then built-ins', () => {
        expect(buildPackageTree(items()).map(n => n.label))
            .toEqual(['Big', 'Registry', SHARED_GROUP, BUILTIN_GROUP]);
    });
    it('counts each item under a node once and names what it holds', () => {
        const big = buildPackageTree(items()).find(n => n.label === 'Big')!;
        expect(nodeItems(big).map(i => i.key).sort()).toEqual(['skill:own', 'skill:part']);
        expect(countText(nodeItems(big))).toBe('2 skills');
        expect(countText([items()[3]])).toBe('1 server');
    });
    it('says whether anything is packaged at all', () => {
        expect(hasPackages(items())).toBe(true);
        expect(hasPackages([mk('mcp:fetch'), mk('skill:Concise')])).toBe(false);
    });
});

function board(groupBy?: 'none' | 'package', place = jest.fn(async () => {})) {
    const model: BenchBoardModel = { items: items(), place };
    render(<BenchBoard bench={model} groupBy={groupBy} />);
    return place;
}
const toggle = (id: string) => fireEvent.click(screen.getByTestId(`group-toggle-${id}`));
const LANE_NAME: Record<string, string> = { always: 'On hand', ondemand: 'Within reach', off: 'Shelved' };
// The row's ⋯ button, then the menu item: the gesture a card's menu takes.
const chooseMove = async (id: string, to: string) => {
    fireEvent.click(screen.getByTestId(`group-move-${id}`));
    await act(async () => { fireEvent.click(screen.getByRole('menuitem', { name: `Move to ${LANE_NAME[to]}` })); });
};

// Open rows are remembered in localStorage; each test starts with none.
beforeEach(() => localStorage.clear());

describe('group row', () => {
    it('says how much of a package split across lanes is in this lane', () => {
        const model: BenchBoardModel = {
            items: [g('skill:a', [['Big']]), g('skill:b', [['Big']]), g('skill:c', [['Big']], { project: 'off' }),
                    g('skill:whole', [['Small']])],
            place: jest.fn(async () => {}),
        };
        render(<BenchBoard bench={model} groupBy="package" />);
        expect(screen.getByTestId('group-share-ondemand|Big')).toHaveTextContent('2 of 3 here');
        expect(screen.getByTestId('group-share-off|Big')).toHaveTextContent('1 of 3 here');
        expect(screen.getByTestId('group-ondemand|Small')).toBeInTheDocument();
        expect(screen.queryByTestId('group-share-ondemand|Small')).toBeNull();   // all of it is here
    });
    it('carries the token total of what is under it', () => {
        board('package');
        expect(screen.getByTestId('group-tokens-ondemand|Big')).toHaveTextContent('20t');      // two cards of 10
        expect(screen.getByTestId('group-tokens-ondemand|Registry')).toHaveTextContent('10t');
    });
    it('remembers which rows are open across a remount, and forgets a closed one', () => {
        const first = render(<BenchBoard bench={{ items: items(), place: jest.fn(async () => {}) }} groupBy="package" />);
        toggle('ondemand|Big');
        toggle('ondemand|Registry');
        toggle('ondemand|Registry');
        expect(JSON.parse(localStorage.getItem(OPEN_GROUPS_KEY)!)).toEqual({ 'ondemand|Big': true });
        first.unmount();
        board('package');
        expect(screen.getByTestId('card-skill:own')).toBeInTheDocument();          // Big is open again
        expect(screen.queryByTestId('card-mcp:quip')).toBeNull();                  // Registry is not
    });
    it('pathTotals counts each item once per path', () => {
        expect(pathTotals(items())).toMatchObject({ Big: 2, 'Big › Set': 1, Registry: 1, [SHARED_GROUP]: 1 });
        expect(pathTotals(items())).not.toHaveProperty('Small');
    });
});

describe('board, flat (default)', () => {
    it('shows cards and no package rows', () => {
        board();
        expect(screen.getByTestId('card-skill:own')).toBeInTheDocument();
        expect(screen.queryByTestId('group-ondemand|Big')).toBeNull();
    });
});

describe('board, by package', () => {
    it('puts each package row in the lane its items occupy, collapsed', () => {
        board('package');
        const reach = within(screen.getByTestId('lane-ondemand'));
        expect(reach.getByTestId('group-ondemand|Big')).toHaveTextContent('Big · 2 skills');
        expect(reach.getByTestId('group-ondemand|Registry')).toHaveTextContent('1 server');
        expect(screen.queryByTestId('card-skill:own')).toBeNull();
    });
    it('draws an unpackaged card in the lane itself, with no row around it', () => {
        board('package');
        const hand = within(screen.getByTestId('lane-always'));
        expect(hand.getByTestId('card-mcp:fetch')).toBeInTheDocument();      // visible with every row collapsed
        expect(hand.queryByTestId('group-always|Not from a package')).toBeNull();
        expect(hand.queryAllByTestId(/^group-always\|/)).toHaveLength(0);
        // The package rows come first, the loose cards after them.
        const model: BenchBoardModel = {
            items: [g('skill:a', [['Big']]), mk('skill:mine', { provenance: 'user' })], place: jest.fn(async () => {}),
        };
        render(<BenchBoard bench={model} groupBy="package" />);
        const row = screen.getAllByTestId('group-ondemand|Big').pop()!;
        const loose = screen.getByTestId('card-skill:mine');
        expect(row.compareDocumentPosition(loose) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    });
    it('opens a row to its cards and nested component rows', () => {
        board('package');
        toggle('ondemand|Big');
        expect(screen.getByTestId('card-skill:own')).toBeInTheDocument();
        expect(screen.queryByTestId('card-skill:part')).toBeNull();            // one level down
        toggle('ondemand|Big › Set');
        expect(screen.getByTestId('card-skill:part')).toBeInTheDocument();
        expect(screen.queryByTestId('shared-in-ondemand|Big › Set|skill:part')).toBeNull();   // one package: no note
        toggle('ondemand|Big');
        expect(screen.queryByTestId('card-skill:own')).toBeNull();             // collapses again
    });
    it('shows a shared item once, under "In several packages", naming the packages', () => {
        board('package');
        expect(screen.queryByTestId('group-ondemand|Small')).toBeNull();       // no row for a package with nothing else here
        expect(screen.getByTestId(`group-ondemand|${SHARED_GROUP}`)).toHaveTextContent(`${SHARED_GROUP} · 1 skill`);
        ['ondemand|Big', 'ondemand|Big › Set', `ondemand|${SHARED_GROUP}`].forEach(toggle);
        expect(screen.getAllByTestId('card-skill:shared')).toHaveLength(1);
        expect(screen.getByTestId(`shared-in-ondemand|${SHARED_GROUP}|skill:shared`)).toHaveTextContent('in Big, Small');
    });
    it('a card shipped by many packages names three and counts the rest', () => {
        const model: BenchBoardModel = {
            items: [g('mcp:builder', [['E'], ['A'], ['D'], ['B'], ['C']], { def: 'ondemand' })],
            place: jest.fn(async () => {}),
        };
        render(<BenchBoard bench={model} groupBy="package" />);
        expect(screen.queryByTestId('group-ondemand|A')).toBeNull();
        toggle(`ondemand|${SHARED_GROUP}`);
        const note = screen.getByTestId(`shared-in-ondemand|${SHARED_GROUP}|mcp:builder`);
        expect(note).toHaveTextContent('in A, B, C +2 more');
        expect(note).toHaveAttribute('title', 'A\nB\nC\nD\nE');
    });
    it('the move menu places every item under the row', async () => {
        const place = board('package');
        await chooseMove('ondemand|Big', 'off');
        expect(place.mock.calls.map(c => [c[0], c[1]]).sort())
            .toEqual([['skill:own', 'off'], ['skill:part', 'off']]);
        expect(screen.queryByTestId('group-confirm')).toBeNull();
    });
    // 2026-12-25: the row had a "move…" <select>; it now has the ⋯ menu a card has.
    it('a package row has the same ⋯ menu as a card, and no pulldown', () => {
        board('package');
        const row = screen.getByTestId('group-row-ondemand|Big');
        expect(row.querySelector('select')).toBeNull();
        const btn = within(row).getByRole('button', { name: 'Move everything in Big' });
        expect(btn).toHaveTextContent('⋯');
        expect(btn).toHaveAttribute('aria-haspopup', 'menu');
        expect(screen.queryByRole('menu')).toBeNull();
        fireEvent.click(btn);
        const menu = screen.getByRole('menu');
        expect(menu.parentElement).toBe(document.body);                 // not clipped by the lane
        expect(menu.style.position).toBe('fixed');
        // Every lane but the one the row is in.
        expect(within(menu).getAllByRole('menuitem').map(m => m.textContent))
            .toEqual(['Move to On hand', 'Move to Shelved']);
        fireEvent.click(btn);
        expect(screen.queryByRole('menu')).toBeNull();                  // the button toggles
    });
    it('the row menu opens on right-click and closes on Escape, an outside press and drag start', () => {
        board('package');
        const row = screen.getByTestId('group-row-ondemand|Big');
        fireEvent.contextMenu(row);
        expect(screen.getByRole('menu')).toBeInTheDocument();
        fireEvent.keyDown(document.body, { key: 'Escape' });
        expect(screen.queryByRole('menu')).toBeNull();
        fireEvent.contextMenu(row);
        fireEvent.mouseDown(screen.getByRole('menu'));
        expect(screen.getByRole('menu')).toBeInTheDocument();           // a press inside keeps it
        fireEvent.mouseDown(screen.getByTestId('lane-off'));
        expect(screen.queryByRole('menu')).toBeNull();
        fireEvent.contextMenu(row);
        fireEvent.dragStart(row, { dataTransfer: mockDataTransfer() });
        expect(screen.queryByRole('menu')).toBeNull();
    });
    it('choosing from the row menu closes it', async () => {
        board('package');
        await chooseMove('ondemand|Big', 'off');
        expect(screen.queryByRole('menu')).toBeNull();
    });
    it('asks before putting a whole package on hand, and Cancel places nothing', async () => {
        const place = board('package');
        await chooseMove('ondemand|Big', 'always');
        expect(screen.getByTestId('group-confirm')).toHaveTextContent('Put all 2 items from Big on hand?');
        expect(place).not.toHaveBeenCalled();
        fireEvent.click(screen.getByTestId('group-confirm-no'));
        expect(screen.queryByTestId('group-confirm')).toBeNull();
        expect(place).not.toHaveBeenCalled();
    });
    it('confirming places them all on hand', async () => {
        const place = board('package');
        await chooseMove('ondemand|Big', 'always');
        await act(async () => { fireEvent.click(screen.getByTestId('group-confirm-yes')); });
        expect(place.mock.calls.map(c => [c[0], c[1]]).sort())
            .toEqual([['skill:own', 'always'], ['skill:part', 'always']]);
        expect(screen.queryByTestId('group-confirm')).toBeNull();
    });
    it('a single-item row goes on hand without asking', async () => {
        const place = board('package');
        await chooseMove('ondemand|Registry', 'always');
        expect(place).toHaveBeenCalledWith('mcp:quip', 'always');
        expect(screen.queryByTestId('group-confirm')).toBeNull();
    });
    it('dragging a row onto a lane moves the package', async () => {
        const place = board('package');
        const dataTransfer = mockDataTransfer();
        fireEvent.dragStart(screen.getByTestId('group-row-ondemand|Big'), { dataTransfer });
        expect(JSON.parse(dataTransfer.getData(GROUP_DRAG_MIME)).label).toBe('Big');
        await act(async () => { fireEvent.drop(screen.getByTestId('lane-off'), { dataTransfer }); });
        expect(place.mock.calls.map(c => [c[0], c[1]]).sort())
            .toEqual([['skill:own', 'off'], ['skill:part', 'off']]);
    });
});

function panelModel(over: Partial<BenchPanelModel> = {}): BenchPanelModel {
    return {
        ready: true, error: null, items: items(), dropped: [],
        weight: { always: 10, ondemand: 40, environment: 0 },
        deltas: { conversation: 0, project: 0, user: 0 },
        lenses: ['project', 'user'], lens: 'project',
        setLens: jest.fn(), place: jest.fn(async () => {}),
        ...over,
    };
}

describe('panel selector', () => {
    beforeEach(() => localStorage.clear());

    it('is not offered when nothing came from a package', () => {
        render(<BenchPanel bench={panelModel({ items: [mk('mcp:fetch', { provenance: 'user' })] })} />);
        expect(screen.getByTestId('bench-board')).toBeInTheDocument();
        expect(screen.queryByTestId('groupby-package')).toBeNull();
    });
    // 2026-12-25: the board opened by package whenever anything was packaged.
    it('starts flat when nothing was chosen, and writes no choice of its own', () => {
        render(<BenchPanel bench={panelModel()} />);
        expect(screen.getByTestId('groupby-none')).toHaveAttribute('aria-selected', 'true');
        expect(screen.getByTestId('groupby-package')).toHaveAttribute('aria-selected', 'false');   // still offered
        expect(screen.getByTestId('card-skill:own')).toBeInTheDocument();
        expect(screen.queryByTestId('group-ondemand|Big')).toBeNull();
        expect(localStorage.getItem(GROUP_PREF_KEY)).toBeNull();
    });
    it('by package is a choice that is remembered, and going back to flat is too', () => {
        const { unmount } = render(<BenchPanel bench={panelModel()} />);
        fireEvent.click(screen.getByTestId('groupby-package'));
        expect(screen.getByTestId('group-ondemand|Big')).toBeInTheDocument();
        fireEvent.click(screen.getByTestId('groupby-none'));
        expect(screen.queryByTestId('group-ondemand|Big')).toBeNull();
        expect(screen.getByTestId('card-skill:own')).toBeInTheDocument();
        expect(localStorage.getItem(GROUP_PREF_KEY)).toBe('none');
        unmount();
        render(<BenchPanel bench={panelModel()} />);
        expect(screen.getByTestId('groupby-none')).toHaveAttribute('aria-selected', 'true');
        expect(screen.queryByTestId('group-ondemand|Big')).toBeNull();
        fireEvent.click(screen.getByTestId('groupby-package'));
        expect(screen.getByTestId('group-ondemand|Big')).toBeInTheDocument();
        expect(localStorage.getItem(GROUP_PREF_KEY)).toBe('package');
    });
    it('opens grouped when that was the remembered choice', () => {
        localStorage.setItem(GROUP_PREF_KEY, 'package');
        render(<BenchPanel bench={panelModel()} />);
        expect(screen.getByTestId('groupby-package')).toHaveAttribute('aria-selected', 'true');
        expect(screen.getByTestId('group-ondemand|Big')).toBeInTheDocument();
    });
});
