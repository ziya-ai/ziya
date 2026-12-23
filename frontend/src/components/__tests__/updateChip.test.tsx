/**
 * @jest-environment jsdom
 *
 * Header update chip (components/UpdateChip.tsx, utils/updateStatus.ts) and
 * its seam with ServerStatusBanner.  Server side: app/utils/update_watch.py.
 */
import React from 'react';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';

jest.mock('../../context/ThemeContext', () => ({ useTheme: () => ({ isDarkMode: false }) }));
jest.mock('../../context/ConversationListContext', () => ({
    useConversationList: () => ({ conversations: [{ id: 'c1', title: 'venv fix' }] }),
}));
jest.mock('../../context/ProjectContext', () => ({ useProject: () => ({ currentProject: { id: 'p1' } }) }));
// The real module pulls in the task-binding API; only the event name is used.
jest.mock('../../hooks/useTaskBindings', () => ({ TASK_CARD_OPEN_EVENT: 'task-card-open' }));
const mockServerStatus = { isServerReachable: true };
jest.mock('../../context/ServerStatusContext', () => ({ useServerStatus: () => mockServerStatus }));

import { QueuedPanel, UpdateChip, UpdatePanel } from '../UpdateChip';
import { ServerStatusBanner } from '../ServerStatusBanner';
import * as us from '../../utils/updateStatus';

const base = (over: Partial<us.UpdateStatus> = {}): us.UpdateStatus => ({
    boot_id: 'boot-1', running_version: '1.0',
    update: { version: '2.0', ready: true, notes_url: null },
    preparing: false, prepare_failed: false, busy: [], restart_requested: false, restart_forced: false,
    restarting: false, auto_restart: false, can_restart: true, ...over,
});

let calls: Array<{ url: string; init?: RequestInit }>;
let statusBody: us.UpdateStatus | null;   // null: the server is unreachable

beforeEach(() => {
    us._resetUpdateForTests();
    localStorage.clear();
    calls = [];
    mockServerStatus.isServerReachable = true;
    window.matchMedia = window.matchMedia || ((() => ({
        matches: false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {},
    })) as any);
    (global as any).fetch = jest.fn(async (url: string, init?: RequestInit) => {
        calls.push({ url, init });
        if (statusBody === null) throw new TypeError('Failed to fetch');
        const body = init?.body ? JSON.parse(String(init.body)) : {};
        if (url === '/api/update/restart') statusBody = {
            ...statusBody, restart_requested: !body.cancel,
            restart_forced: !body.cancel && (!!statusBody.restart_forced || !!body.force),
        };
        if (url === '/api/update/prefs') statusBody = { ...statusBody, auto_restart: body.auto_restart };
        return { ok: true, json: async () => statusBody };
    });
});

const poll = () => act(async () => { await us.pollUpdateStatus(); });

it('shows nothing when no newer version is installed', async () => {
    statusBody = base({ update: null });
    render(<UpdateChip />);
    await waitFor(() => expect(calls.length).toBe(1));
    await poll();
    expect(screen.queryByTestId('update-chip')).toBeNull();
});

it('chip → popover → Restart now asks the server, and the chip shows the queued restart', async () => {
    statusBody = base();
    render(<UpdateChip />);
    fireEvent.click(await screen.findByTestId('update-chip'));
    fireEvent.click(await screen.findByRole('button', { name: 'Restart now' }));
    await waitFor(() => expect(calls.some(c => c.url === '/api/update/restart')).toBe(true));
    expect(await screen.findByText('Restarting…')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeTruthy();
});

it('names what a restart would stop and queues behind it', () => {
    render(<UpdatePanel status={base({ busy: [{ kind: 'chat', id: 'c1' }, { kind: 'task_run', id: 'r1' }] })}
        onDone={() => {}} />);
    expect(screen.getByText('venv fix')).toBeTruthy();
    expect(screen.getByText('A Task Card run')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Restart when these finish' })).toBeTruthy();
});

// 2026-11-20: the list named the work but gave no way to reach it.
describe('each thing a restart would stop can be opened', () => {
    // Stands in for ZiyaLinkNavigator: a document capture listener that
    // swallows a ziya:// click, which is why the panel listens on window.
    const swallow = (e: Event) => {
        if (!(e.target as Element).closest('a[href^="ziya://"]')) return;
        e.preventDefault(); e.stopPropagation();
    };
    beforeEach(() => document.addEventListener('click', swallow, true));
    afterEach(() => document.removeEventListener('click', swallow, true));

    const panel = (busy: us.BusyItem[]) => {
        const done = jest.fn();
        render(<UpdatePanel status={base({ busy })} onDone={done} />);
        return done;
    };

    it('a response links to its conversation, and following it closes the panel', () => {
        const done = panel([{ kind: 'chat', id: 'c1' }, { kind: 'chat', id: 'elsewhere' }]);
        const known = screen.getByText('venv fix').closest('a')!;
        expect(known.getAttribute('href')).toBe('ziya://chat/c1');
        // Not in this tab's list (another project): still a link.
        expect(screen.getByText('a conversation').closest('a')!.getAttribute('href'))
            .toBe('ziya://chat/elsewhere');
        expect(done).not.toHaveBeenCalled();
        fireEvent.click(known);
        expect(done).toHaveBeenCalledTimes(1);
    });

    it('a run or delegate plan started from a conversation links to that conversation', () => {
        panel([
            { kind: 'task_run', id: 'r1', label: 'Nightly report', card_id: 'k1', project_id: 'p1', conversation_id: 'conv-9' },
            { kind: 'delegates', id: 'pl1', label: 'Migrate', project_id: 'p2', conversation_id: 'conv-src' },
        ]);
        expect(screen.getByText('Nightly report').closest('a')!.getAttribute('href')).toBe('ziya://chat/conv-9');
        expect(screen.getByText('Migrate').closest('a')!.getAttribute('href')).toBe('ziya://chat/conv-src');
    });

    it('a scheduled run in this project opens its card in the deck', () => {
        const opened: any[] = [];
        const onOpen = (e: Event) => opened.push((e as CustomEvent).detail);
        window.addEventListener('task-card-open', onOpen);
        const done = panel([{ kind: 'task_run', id: 'r2', label: 'Sweep', card_id: 'k2', project_id: 'p1' }]);
        fireEvent.click(screen.getByText('Sweep'));
        window.removeEventListener('task-card-open', onOpen);
        expect(opened).toEqual([{ cardId: 'k2' }]);
        expect(done).toHaveBeenCalledTimes(1);
    });

    it('a scheduled run in another project links to that project', () => {
        panel([{ kind: 'task_run', id: 'r3', label: 'Sweep', card_id: 'k2', project_id: 'p2' }]);
        expect(screen.getByText('Sweep').closest('a')).toBeNull();
        expect(screen.getByText('another project').closest('a')!.getAttribute('href')).toBe('ziya://project/p2');
    });

    it('the mocked event name is the one App listens for', () => {
        const fs = require('fs'); const path = require('path');
        const src = fs.readFileSync(path.resolve(__dirname, '..', '..', 'hooks', 'useTaskBindings.ts'), 'utf8');
        expect(src).toContain("TASK_CARD_OPEN_EVENT = 'task-card-open'");
        const app = fs.readFileSync(path.resolve(__dirname, '..', 'App.tsx'), 'utf8');
        expect(app).toContain('window.addEventListener(TASK_CARD_OPEN_EVENT, onOpenCard)');
    });
});

// 2026-11-20: once the restart was queued the chip was a dead button, so the
// list of what it was waiting for could no longer be reached.
describe('a queued restart still shows what it is waiting for', () => {
    const queued = () => base({
        restart_requested: true,
        busy: [{ kind: 'chat', id: 'c1' }, { kind: 'task_run', id: 'r1', label: 'Sweep', conversation_id: 'conv-9' }],
    });

    it('the chip opens the list, and each entry links to its work', async () => {
        statusBody = queued();
        render(<UpdateChip />);
        const chip = await screen.findByText('Restarting after 2 tasks');
        expect(screen.queryByTestId('update-queued-panel')).toBeNull();
        fireEvent.click(chip);
        const panel = await screen.findByTestId('update-queued-panel');
        expect(panel.textContent).toContain('Restarting into 2.0');
        expect(within(panel).getByText('venv fix').closest('a')!.getAttribute('href')).toBe('ziya://chat/c1');
        expect(within(panel).getByText('Sweep').closest('a')!.getAttribute('href')).toBe('ziya://chat/conv-9');
    });

    it('Cancel restart in the list cancels, and the update panel does not open by itself', async () => {
        statusBody = queued();
        render(<UpdateChip />);
        fireEvent.click(await screen.findByText('Restarting after 2 tasks'));
        const panel = await screen.findByTestId('update-queued-panel');
        fireEvent.click(within(panel).getByRole('button', { name: 'Cancel restart' }));
        await waitFor(() => expect(calls.find(c => c.url === '/api/update/restart')?.init?.body)
            .toBe(JSON.stringify({ cancel: true })));
        expect(await screen.findByText('Update ready')).toBeTruthy();
        expect(screen.queryByTestId('update-panel')).toBeNull();
    });
});

it('the auto-restart switch saves the preference on the server', async () => {
    statusBody = base();
    render(<UpdatePanel status={base()} onDone={() => {}} />);
    fireEvent.click(screen.getByRole('switch'));
    await waitFor(() => expect(calls.find(c => c.url === '/api/update/prefs')?.init?.body)
        .toBe(JSON.stringify({ auto_restart: true })));
});

it('Later hides the chip until a newer version appears', async () => {
    statusBody = base();
    const done = jest.fn();
    render(<UpdatePanel status={base()} onDone={done} />);
    fireEvent.click(screen.getByRole('button', { name: 'Later' }));
    expect(done).toHaveBeenCalled();
    expect(us.isDismissed('2.0')).toBe(true);
    expect(us.isDismissed('3.0')).toBe(false);
});

it('a planned restart replaces the unreachable banner with the restarting card', async () => {
    statusBody = base({ restart_requested: true });
    await poll();
    statusBody = null;
    await poll();
    expect(us.isPlannedRestart()).toBe(true);
    mockServerStatus.isServerReachable = false;
    render(<><ServerStatusBanner /><UpdateChip /></>);
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByTestId('update-restarting').textContent).toContain('2.0');
});

it('an outage nobody planned still shows the unreachable banner', async () => {
    statusBody = base();                        // update ready, no restart asked, auto off
    await poll();
    statusBody = null;
    await poll();
    expect(us.isPlannedRestart()).toBe(false);
    mockServerStatus.isServerReachable = false;
    render(<ServerStatusBanner />);
    expect(screen.getByRole('alert')).toBeTruthy();
});

it('the tab that asked reloads on the new boot id; any other tab only offers to', async () => {
    const reload = jest.spyOn(us.updateHooks, 'reload').mockImplementation(() => {});
    statusBody = base();
    await poll();
    await act(async () => { await us.requestRestart(); });
    statusBody = null;
    await poll();
    statusBody = base({ boot_id: 'boot-2', update: null, running_version: '2.0' });
    await poll();
    expect(reload).toHaveBeenCalledTimes(1);

    us._resetUpdateForTests();
    reload.mockClear();
    statusBody = base({ auto_restart: true });  // auto-restart: this tab did not ask
    await poll();
    statusBody = base({ boot_id: 'boot-2', update: null, running_version: '2.0' });
    await poll();
    expect(reload).not.toHaveBeenCalled();
    expect(us.getUpdateState().restartedInto).toBe('2.0');
    reload.mockRestore();
});

// 2026-12-12: with many things running the list ran off the bottom of the
// window and the buttons under it could not be reached; and a restart could
// only wait for that work.
describe('a long list scrolls, and Restart now does not wait', () => {
    const many = (n: number): us.BusyItem[] =>
        Array.from({ length: n }, (_, i) => ({ kind: 'task_run' as const, id: `r${i}`, label: `Run ${i}` }));
    const restartCalls = () => calls.filter(c => c.url === '/api/update/restart');

    it('the list in the update panel scrolls, with every entry and the buttons after it', () => {
        render(<UpdatePanel status={base({ busy: many(60) })} onDone={() => {}} />);
        const list = screen.getByTestId('update-busy-list');
        expect(list.style.overflowY).toBe('auto');
        expect(list.style.maxHeight).toBe('40vh');
        expect(within(list).getByText('Run 0')).toBeTruthy();
        expect(within(list).getByText('Run 59')).toBeTruthy();
        expect(screen.getByRole('button', { name: 'Restart when these finish' })).toBeTruthy();
        expect(screen.getByRole('button', { name: 'Restart now' })).toBeTruthy();
    });

    it('the list behind a queued restart scrolls too', () => {
        render(<QueuedPanel status={base({ restart_requested: true, busy: many(60) })} onDone={() => {}} />);
        const list = within(screen.getByTestId('update-queued-panel')).getByTestId('update-busy-list');
        expect(list.style.overflowY).toBe('auto');
        expect(list.style.maxHeight).toBe('40vh');
    });

    it('with nothing running there is one Restart now, and it does not force', async () => {
        statusBody = base();
        render(<UpdatePanel status={statusBody} onDone={() => {}} />);
        const buttons = screen.getAllByRole('button', { name: 'Restart now' });
        expect(buttons).toHaveLength(1);
        fireEvent.click(buttons[0]);
        await waitFor(() => expect(restartCalls()).toHaveLength(1));
        expect(restartCalls()[0].init!.body).toBe('{}');
    });

    it('with work listed, Restart when these finish waits and Restart now forces', async () => {
        statusBody = base({ busy: many(2) });
        render(<UpdatePanel status={statusBody} onDone={() => {}} />);
        fireEvent.click(screen.getByRole('button', { name: 'Restart when these finish' }));
        await waitFor(() => expect(restartCalls()).toHaveLength(1));
        expect(restartCalls()[0].init!.body).toBe('{}');
        fireEvent.click(screen.getByRole('button', { name: 'Restart now' }));
        await waitFor(() => expect(restartCalls()).toHaveLength(2));
        expect(restartCalls()[1].init!.body).toBe(JSON.stringify({ force: true }));
    });

    it('Restart now from the queued list forces, and the chip stops counting tasks', async () => {
        statusBody = base({ restart_requested: true, busy: many(2) });
        render(<UpdateChip />);
        fireEvent.click(await screen.findByText('Restarting after 2 tasks'));
        const panel = await screen.findByTestId('update-queued-panel');
        fireEvent.click(within(panel).getByRole('button', { name: 'Restart now' }));
        await waitFor(() => expect(restartCalls().map(c => c.init!.body)).toEqual([JSON.stringify({ force: true })]));
        expect(await screen.findByText('Restarting…')).toBeTruthy();
        expect(screen.queryByText('Restarting after 2 tasks')).toBeNull();
        expect(us.restartLooksPlanned()).toBe(true);
    });
});

// 2026-12-18: both panels were a fixed 300px, so a long conversation title
// or run label wrapped over several lines of a tall, narrow box.  jsdom does
// no layout and drops the `min-content` / `max-content` keywords, so this
// checks the limits the panel and its list are given, not rendered widths.
describe('a panel grows to fit a wide entry, within the window', () => {
    const wide: us.BusyItem[] = [{ kind: 'task_run', id: 'r1', label: 'A run label much wider than three hundred pixels' }];
    const cases: Array<[string, () => void]> = [
        ['update-panel', () => { render(<UpdatePanel status={base({ busy: wide })} onDone={() => {}} />); }],
        ['update-queued-panel', () => {
            render(<QueuedPanel status={base({ restart_requested: true, busy: wide })} onDone={() => {}} />);
        }],
    ];
    it.each(cases)('%s is at least 300px, not fixed at it, and capped by the window', (testId, mount) => {
        mount();
        const panel = screen.getByTestId(testId);
        expect(panel.style.width).not.toBe('300px');
        expect(panel.style.minWidth).toBe('300px');
        expect(panel.style.maxWidth).toContain('100vw');
        const list = within(panel).getByTestId('update-busy-list');
        expect(within(list).getByText(wide[0].label!)).toBeTruthy();
        // The list is what widens the panel; it has the same cap and still scrolls.
        expect(list.style.maxWidth).toBe(panel.style.maxWidth);
        expect(list.style.minWidth).toBe('100%');
        expect(list.style.overflowY).toBe('auto');
    });
});
