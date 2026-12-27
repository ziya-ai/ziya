/**
 * @jest-environment jsdom
 *
 * A package row moved as one is ONE placement call, and the board says so
 * while it runs.  Reported 2026-12-26: a 28-skill package moved from Shelved
 * placed its items one request at a time (about 15 s apart) with nothing on
 * screen, and the move to On hand looked as if it did nothing.
 */
import React from 'react';
import { act, fireEvent, render, screen } from '@testing-library/react';
import '@testing-library/jest-dom';
import { BenchBoard, BenchBoardModel } from '../BenchBoard';
import { GROUP_DRAG_MIME } from '../PackageLane';
import { mk, mockDataTransfer } from '../benchTestUtils';
import { placeBenchMany, BenchPlacementRejected } from '../../../apis/benchApi';
import type { BenchItemView } from '../../../hooks/useBench';

const g = (key: string, groups: string[][], opts: Parameters<typeof mk>[1] = {}): BenchItemView =>
    ({ ...mk(key, { provenance: 'user', ...opts }), groups });

// A package that is shelved at the project lens, plus one item already within reach.
const items = () => [
    g('skill:a', [['Big']], { project: 'off' }),
    g('skill:b', [['Big']], { project: 'off' }),
    g('skill:c', [['Big']], { project: 'off' }),
    g('skill:solo', [['Solo']], { project: 'off' }),
];

type Moves = Array<{ key: string; state: string | null }>;

function board(placeMany?: jest.Mock) {
    const place = jest.fn(async () => {});
    const model: BenchBoardModel = { items: items(), place, placeMany };
    render(<BenchBoard bench={model} groupBy="package" />);
    return { place };
}
const LANE_NAME: Record<string, string> = { always: 'On hand', ondemand: 'Within reach', off: 'Shelved' };
const chooseMove = async (id: string, to: string) => {
    fireEvent.click(screen.getByTestId(`group-move-${id}`));
    await act(async () => { fireEvent.click(screen.getByRole('menuitem', { name: `Move to ${LANE_NAME[to]}` })); });
};
const sorted = (m: Moves) => [...m].sort((x, y) => x.key.localeCompare(y.key));

beforeEach(() => localStorage.clear());

describe('package row, moved in one call', () => {
    it('Shelved to Within reach is one placeMany with every item, and no place', async () => {
        const placeMany = jest.fn(async (_m: Moves) => {});
        const { place } = board(placeMany);
        await chooseMove('off|Big', 'ondemand');
        expect(placeMany).toHaveBeenCalledTimes(1);
        // The lane these skills inherit is Within reach, so the pin is cleared.
        expect(sorted(placeMany.mock.calls[0][0])).toEqual([
            { key: 'skill:a', state: null }, { key: 'skill:b', state: null }, { key: 'skill:c', state: null },
        ]);
        expect(place).not.toHaveBeenCalled();
    });

    it('Shelved to On hand asks, then is one placeMany of always', async () => {
        const placeMany = jest.fn(async (_m: Moves) => {});
        const { place } = board(placeMany);
        await chooseMove('off|Big', 'always');
        expect(screen.getByTestId('group-confirm')).toHaveTextContent('Put all 3 items from Big on hand?');
        expect(placeMany).not.toHaveBeenCalled();
        await act(async () => { fireEvent.click(screen.getByTestId('group-confirm-yes')); });
        expect(placeMany).toHaveBeenCalledTimes(1);
        expect(sorted(placeMany.mock.calls[0][0])).toEqual([
            { key: 'skill:a', state: 'always' }, { key: 'skill:b', state: 'always' }, { key: 'skill:c', state: 'always' },
        ]);
        expect(place).not.toHaveBeenCalled();
        expect(screen.queryByTestId('group-confirm')).toBeNull();
    });

    it('a drag onto a lane takes the same single call', async () => {
        const placeMany = jest.fn(async (_m: Moves) => {});
        board(placeMany);
        const dataTransfer = mockDataTransfer();
        fireEvent.dragStart(screen.getByTestId('group-row-off|Big'), { dataTransfer });
        expect(JSON.parse(dataTransfer.getData(GROUP_DRAG_MIME)).keys).toHaveLength(3);
        await act(async () => { fireEvent.drop(screen.getByTestId('lane-ondemand'), { dataTransfer }); });
        expect(placeMany).toHaveBeenCalledTimes(1);
        expect(placeMany.mock.calls[0][0]).toHaveLength(3);
    });

    it('says what is moving until the call returns, and holds the lanes', async () => {
        let done!: () => void;
        const placeMany = jest.fn((_m: Moves) => new Promise<void>(r => { done = r; }));
        board(placeMany);
        expect(screen.queryByTestId('group-moving')).toBeNull();
        await chooseMove('off|Big', 'ondemand');
        expect(screen.getByTestId('group-moving')).toHaveTextContent('Moving 3 items from Big to Within reach…');
        expect(screen.getByTestId('lane-off').parentElement).toHaveAttribute('aria-busy', 'true');
        // A second move while one is in flight is not started.
        const dataTransfer = mockDataTransfer();
        fireEvent.dragStart(screen.getByTestId('group-row-off|Big'), { dataTransfer });
        await act(async () => { fireEvent.drop(screen.getByTestId('lane-always'), { dataTransfer }); });
        expect(placeMany).toHaveBeenCalledTimes(1);
        expect(screen.queryByTestId('group-confirm')).toBeNull();
        await act(async () => { done(); });
        expect(screen.queryByTestId('group-moving')).toBeNull();
        expect(screen.getByTestId('lane-off').parentElement).toHaveAttribute('aria-busy', 'false');
    });

    it('a refused move is named on the board and the progress line goes away', async () => {
        const placeMany = jest.fn(async (_m: Moves) => { throw new BenchPlacementRejected('unknown_key', 'skill:a'); });
        board(placeMany);
        await chooseMove('off|Big', 'ondemand');
        expect(screen.getByRole('status')).toHaveTextContent('Big: unknown_key');
        expect(screen.queryByTestId('group-moving')).toBeNull();
    });

    it('a failure with no reason still says the move did not happen', async () => {
        const placeMany = jest.fn(async (_m: Moves) => { throw new Error('bench PUT failed: 500'); });
        board(placeMany);
        await chooseMove('off|Big', 'ondemand');
        expect(screen.getByRole('status')).toHaveTextContent('Could not move Big');
    });

    it('a one-item row is a plain place', async () => {
        const placeMany = jest.fn(async (_m: Moves) => {});
        const { place } = board(placeMany);
        await chooseMove('off|Solo', 'always');
        expect(place).toHaveBeenCalledWith('skill:solo', 'always');
        expect(placeMany).not.toHaveBeenCalled();
    });

    it('without placeMany the items are still placed, one at a time', async () => {
        const { place } = board();
        await chooseMove('off|Big', 'ondemand');
        expect(place.mock.calls.map(c => c[0]).sort()).toEqual(['skill:a', 'skill:b', 'skill:c']);
    });
});

// 2026-12-26: the question was a line of plain text above the lanes.  The
// reporter never saw it, so "move to On hand" looked like it did nothing.
describe('the On hand question is asked where the package is going', () => {
    it('sits inside the On hand lane, under its header, and nowhere else', async () => {
        board(jest.fn(async (_m: Moves) => {}));
        await chooseMove('off|Big', 'always');
        const lane = screen.getByTestId('lane-always');
        const ask = screen.getByTestId('group-confirm');
        expect(lane).toContainElement(ask);
        expect(screen.getByTestId('lane-off')).not.toContainElement(ask);
        expect(screen.getAllByTestId('group-confirm')).toHaveLength(1);
        expect(lane.querySelector('header')!.nextElementSibling).toBe(ask);
        expect(ask).toHaveAttribute('role', 'alertdialog');
        expect(ask).toHaveAccessibleName('Put 3 items from Big on hand?');
    });

    it('marks the lane and gives the Move button the focus', async () => {
        board(jest.fn(async (_m: Moves) => {}));
        const lane = screen.getByTestId('lane-always');
        await chooseMove('off|Big', 'always');
        expect(lane.style.border).toBe('1px solid #d48806');
        expect(screen.getByTestId('lane-off').style.border).not.toBe('1px solid #d48806');   // only the lane that asks
        expect(screen.getByTestId('group-confirm-yes')).toHaveFocus();
        // The border going back is not asserted: jsdom drops the lane's
        // resting border (a var() value), so it keeps the last one it parsed.
        fireEvent.click(screen.getByTestId('group-confirm-no'));
        expect(screen.queryByTestId('group-confirm')).toBeNull();
    });

    it('Escape cancels the question, places nothing, and does not reach the modal', async () => {
        const placeMany = jest.fn(async (_m: Moves) => {});
        const onOuterKey = jest.fn();
        const place = jest.fn(async () => {});
        render(
            <div onKeyDown={onOuterKey}>
                <BenchBoard bench={{ items: items(), place, placeMany }} groupBy="package" />
            </div>);
        await chooseMove('off|Big', 'always');
        fireEvent.keyDown(screen.getByTestId('group-confirm-yes'), { key: 'Escape' });
        expect(screen.queryByTestId('group-confirm')).toBeNull();
        expect(onOuterKey).not.toHaveBeenCalled();
        expect(placeMany).not.toHaveBeenCalled();
        expect(place).not.toHaveBeenCalled();
    });

    it('a drop on the lane asks there too', async () => {
        board(jest.fn(async (_m: Moves) => {}));
        const dataTransfer = mockDataTransfer();
        fireEvent.dragStart(screen.getByTestId('group-row-off|Big'), { dataTransfer });
        await act(async () => { fireEvent.drop(screen.getByTestId('lane-always'), { dataTransfer }); });
        expect(screen.getByTestId('lane-always')).toContainElement(screen.getByTestId('group-confirm'));
    });
});

describe('placeBenchMany', () => {
    const realFetch = global.fetch;
    afterEach(() => { global.fetch = realFetch; });

    it('sends every move in one PUT to /bench/place-many', async () => {
        const fetchMock = jest.fn(async () => ({ ok: true, status: 200, json: async () => ({ items: [] }) }));
        global.fetch = fetchMock as unknown as typeof fetch;
        const moves = [{ key: 'skill:a', state: 'ondemand' as const }, { key: 'skill:b', state: null }];
        await placeBenchMany('p 1', moves, 'conversation', 'c1');
        expect(fetchMock).toHaveBeenCalledTimes(1);
        const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
        expect(url).toBe('/api/v1/projects/p%201/bench/place-many');
        expect(init.method).toBe('PUT');
        expect(JSON.parse(String(init.body))).toEqual({ moves, layer: 'conversation', conversation_id: 'c1', via: 'hub' });
    });

    it('a 409 is a BenchPlacementRejected carrying the reason and key', async () => {
        global.fetch = jest.fn(async () => ({
            ok: false, status: 409, json: async () => ({ detail: { reason: 'unknown_key', key: 'skill:x' } }),
        })) as unknown as typeof fetch;
        await expect(placeBenchMany('p', [{ key: 'skill:x', state: 'off' }], 'project'))
            .rejects.toMatchObject({ reason: 'unknown_key', key: 'skill:x' });
    });
});
